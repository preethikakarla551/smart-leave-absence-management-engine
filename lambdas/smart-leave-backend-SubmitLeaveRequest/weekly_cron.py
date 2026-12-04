import boto3
import os
from collections import defaultdict
from botocore.exceptions import ClientError

# Initialize AWS clients
dynamodb = boto3.resource('dynamodb')
ses = boto3.client('ses')

balances_table = dynamodb.Table('leave_balances')
config_table = dynamodb.Table('leave_type_config')
employees_table = dynamodb.Table('employees')

SENDER_EMAIL = os.environ.get('SENDER_EMAIL', 'hr.f13.intern@gmail.com')


def scan_all(table):
    """
    COST/CORRECTNESS FIX: a single scan() returns at most 1 MB.
    Follow LastEvaluatedKey so no employee or balance is skipped as the tables grow.
    """
    items = []
    kwargs = {}
    while True:
        response = table.scan(**kwargs)
        items.extend(response.get('Items', []))
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            return items
        kwargs['ExclusiveStartKey'] = last_key


def is_email_verified(email):
    """
    Checks SES identity verification status.
    If not verified, triggers a verification request email.
    """
    try:
        response = ses.get_identity_verification_attributes(
            Identities=[email]
        )
        attr = response.get('VerificationAttributes', {}).get(email, {})
        status = attr.get('VerificationStatus', 'Pending')

        if status != 'Success':
            print(f"Email {email} status is '{status}'. Triggering verification request...")
            ses.verify_email_identity(EmailAddress=email)
            return False
        return True

    except Exception as e:
        print(f"Error checking verification for {email}: {str(e)}")
        return False


def record_snapshot(allocated, used, available, carry_forward):
    """
    COST OPTIMISATION: what the email shows for one leave type.
    It is stored on the leave_balances record after an email is sent;
    if every record still matches, the balance has not changed and the email is skipped.
    (Stored on leave_balances, which this function may already update, so no new permission is needed.)
    """
    return f"{allocated}|{used}|{available}|{carry_forward}"


def lambda_handler(event, context):
    print("Starting weekly carry-forward calculation and consolidated summary dispatch...")

    sent = 0
    skipped_unchanged = 0
    skipped_unverified = 0
    balance_writes = 0

    try:
        # 1. Fetch leave type configurations for carry-forward limits
        configs = {item.get('leave_type_id'): item for item in scan_all(config_table)}

        # 2. Fetch employee email mappings
        employees = {emp.get('employee_id'): emp.get('employee_email') for emp in scan_all(employees_table)}

        # 3. Fetch all employee leave balances
        balances = scan_all(balances_table)

        # Group balances by employee_id so we can send 1 email per employee
        employee_records = defaultdict(list)

        for record in balances:
            employee_id = record.get('employee_id')
            balance_key = record.get('balance_key')  # e.g., 'CASUAL#2026'
            leave_type = balance_key.split('#')[0] if balance_key else 'UNKNOWN'

            allocated = float(record.get('allocated', 0))
            available = float(record.get('available', 0))
            used = float(record.get('used', 0))

            # Get configuration limit for this leave type
            leave_config = configs.get(leave_type, {})
            max_carry_forward = float(leave_config.get('carry_forward_max', 0))

            # Calculate carry forward amount without touching live 'available' field
            carry_forward_next_year = min(available, max_carry_forward)

            # COST OPTIMISATION: write only when the value actually changed
            if record.get('available_carry_forward_next_year') != str(carry_forward_next_year):
                balances_table.update_item(
                    Key={'employee_id': employee_id, 'balance_key': balance_key},
                    UpdateExpression="SET available_carry_forward_next_year = :val",
                    ExpressionAttributeValues={':val': str(carry_forward_next_year)}
                )
                balance_writes += 1

            snapshot = record_snapshot(allocated, used, available, carry_forward_next_year)

            # Append to employee's grouped list
            employee_records[employee_id].append({
                'balance_key': balance_key,
                'leave_type': leave_type,
                'allocated': allocated,
                'used': used,
                'available': available,
                'carry_forward': carry_forward_next_year,
                'snapshot': snapshot,
                'changed': record.get('last_emailed_snapshot') != snapshot
            })

        # 4. Dispatch a consolidated email only to employees whose balance changed
        for employee_id, records in employee_records.items():
            employee_email = employees.get(employee_id)
            if not employee_email:
                continue

            if not any(rec['changed'] for rec in records):
                skipped_unchanged += 1
                print(f"Skipped summary email for {employee_email} (no balance change since last summary).")
                continue

            if is_email_verified(employee_email):
                subject = "Your Weekly Leave Balance & Carry-Forward Summary"

                # Build the multi-leave breakdown section
                breakdown_lines = []
                for rec in records:
                    breakdown_lines.append(
                        f"• Leave Type: {rec['leave_type']}\n"
                        f"  - Allocated Quota: {rec['allocated']} days\n"
                        f"  - Used: {rec['used']} days\n"
                        f"  - Current Available Balance: {rec['available']} days\n"
                        f"  - Projected Carry-Forward for Next Year: {rec['carry_forward']} days\n"
                    )

                leave_details_text = "\n".join(breakdown_lines)

                body_text = (
                    f"Dear Employee,\n\n"
                    f"This is an automated notification regarding your weekly leave balance update and annual carry-forward re-crediting process.\n\n"
                    f"Here is the summary of your leave balances across all categories:\n\n"
                    f"{leave_details_text}\n"
                    f"Best regards,\n"
                    f"Human Resources Department\n"
                    f"Smart Leave System"
                )

                try:
                    ses.send_email(
                        Source=SENDER_EMAIL,
                        Destination={'ToAddresses': [employee_email]},
                        Message={
                            'Subject': {'Data': subject},
                            'Body': {'Text': {'Data': body_text}}
                        }
                    )
                    sent += 1
                    print(f"Consolidated summary email sent successfully to {employee_email}")

                    # Remember what was sent, so an unchanged balance is not emailed again
                    for rec in records:
                        balances_table.update_item(
                            Key={'employee_id': employee_id, 'balance_key': rec['balance_key']},
                            UpdateExpression="SET last_emailed_snapshot = :snap",
                            ExpressionAttributeValues={':snap': rec['snapshot']}
                        )
                except ClientError as e:
                    print(f"Failed to send email to {employee_email}: {e.response['Error']['Message']}")
            else:
                skipped_unverified += 1
                print(f"Skipped summary email for {employee_email} (verification pending/sent).")

        # One line per run for measuring the saving in CloudWatch Logs
        print(
            f"WEEKLY_SUMMARY_RESULT sent={sent} skipped_unchanged={skipped_unchanged} "
            f"skipped_unverified={skipped_unverified} balance_writes={balance_writes}"
        )

        return {
            "statusCode": 200,
            "body": "Weekly consolidated carry-forward calculation and summary dispatch executed successfully."
        }

    except Exception as e:
        print(f"Error executing weekly cron: {str(e)}")
        raise e