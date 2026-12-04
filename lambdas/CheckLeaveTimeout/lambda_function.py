
import os
import json
import html
import boto3

from datetime import datetime, timezone, timedelta
from botocore.exceptions import ClientError

REGION = "us-east-2"

dynamodb = boto3.resource("dynamodb", region_name=REGION)
sns = boto3.client("sns", region_name=REGION)
ses = boto3.client("ses", region_name=REGION)

requests_table = dynamodb.Table(os.environ["LEAVE_REQUESTS_TABLE"])
employees_table = dynamodb.Table(os.environ["EMPLOYEES_TABLE"])

SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]
SENDER_EMAIL = os.environ["SENDER_EMAIL"]
HR_EMAIL = os.environ["HR_EMAIL"]

TIMEOUT_HOURS = 48


def parse_timestamp(value):
    if not value:
        return None

    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        return dt.astimezone(timezone.utc)

    except (ValueError, TypeError):
        return None


def get_manager_email(manager_id):
    response = employees_table.get_item(
        Key={"employee_id": manager_id}
    )

    return response.get("Item", {}).get("employee_email")



def send_email(recipient, subject, message, request):
    employee_name = html.escape(str(request.get("employee_name", "Employee")))
    employee_id = html.escape(str(request.get("employee_id", "N/A")))
    request_id = html.escape(str(request.get("request_id", "N/A")))
    leave_type = html.escape(str(request.get("leave_type", "N/A")).replace("_", " ").title())
    start_date = html.escape(str(request.get("start_date", "N/A")))
    end_date = html.escape(str(request.get("end_date", "N/A")))
    total_days = html.escape(str(request.get("total_days", "N/A")))
    status = html.escape(str(request.get("status", "PENDING")))
    safe_message = html.escape(message)

    html_body = f"""
    <!DOCTYPE html>
    <html>
    <body style="margin:0;padding:0;background-color:#f3f5f8;
                 font-family:Arial,Helvetica,sans-serif;color:#263445;">

      <table width="100%" cellpadding="0" cellspacing="0"
             style="background-color:#f3f5f8;padding:30px 12px;">
        <tr>
          <td align="center">

            <table width="600" cellpadding="0" cellspacing="0"
                   style="max-width:600px;width:100%;background:#ffffff;
                          border-radius:10px;overflow:hidden;">

              <tr>
                <td style="background:#172b4d;padding:25px 30px;">
                  <h1 style="margin:0;color:#ffffff;font-size:23px;">
                    SMART LEAVE
                  </h1>
                  <p style="margin:7px 0 0;color:#dce6f5;font-size:12px;
                            letter-spacing:1px;">
                    LEAVE &amp; ABSENCE MANAGEMENT SYSTEM
                  </p>
                </td>
              </tr>

              <tr>
                <td style="padding:30px;">

                  <div style="display:inline-block;background:#fff3cd;
                              color:#856404;padding:8px 12px;
                              border-radius:5px;font-size:11px;
                              font-weight:bold;letter-spacing:.5px;">
                    ACTION REQUIRED | 48-HOUR ALERT
                  </div>

                  <h2 style="color:#172b4d;font-size:23px;
                             margin:22px 0 12px;">
                    Approval response overdue
                  </h2>

                  <p style="font-size:14px;line-height:1.7;color:#526174;">
                    {safe_message}
                  </p>

                  <table width="100%" cellpadding="0" cellspacing="0"
                         style="background:#f6f8fb;border:1px solid #e4e9f0;
                                border-radius:8px;margin-top:24px;">
                    <tr>
                      <td colspan="2" style="padding:17px 18px 12px;">
                        <strong style="font-size:13px;color:#172b4d;">
                          LEAVE REQUEST DETAILS
                        </strong>
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:10px 18px;color:#68778a;font-size:13px;">
                        Employee
                      </td>
                      <td align="right" style="padding:10px 18px;
                          font-size:13px;font-weight:bold;">
                        {employee_name}
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:10px 18px;color:#68778a;font-size:13px;">
                        Employee ID
                      </td>
                      <td align="right" style="padding:10px 18px;font-size:13px;">
                        {employee_id}
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:10px 18px;color:#68778a;font-size:13px;">
                        Request ID
                      </td>
                      <td align="right" style="padding:10px 18px;font-size:13px;">
                        {request_id}
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:10px 18px;color:#68778a;font-size:13px;">
                        Leave type
                      </td>
                      <td align="right" style="padding:10px 18px;font-size:13px;">
                        {leave_type}
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:10px 18px;color:#68778a;font-size:13px;">
                        Start date
                      </td>
                      <td align="right" style="padding:10px 18px;font-size:13px;">
                        {start_date}
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:10px 18px;color:#68778a;font-size:13px;">
                        End date
                      </td>
                      <td align="right" style="padding:10px 18px;font-size:13px;">
                        {end_date}
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:10px 18px;color:#68778a;font-size:13px;">
                        Duration
                      </td>
                      <td align="right" style="padding:10px 18px;font-size:13px;">
                        {total_days} days
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:14px 18px;color:#68778a;font-size:13px;">
                        Current status
                      </td>
                      <td align="right" style="padding:14px 18px;">
                        <span style="background:#fff3cd;color:#856404;
                                     padding:6px 12px;border-radius:4px;
                                     font-size:11px;font-weight:bold;">
                          {status}
                        </span>
                      </td>
                    </tr>
                  </table>

                  <h3 style="font-size:15px;color:#172b4d;margin:25px 0 8px;">
                    Required action
                  </h3>

                  <p style="font-size:14px;line-height:1.7;color:#526174;">
                    Please access the Smart Leave portal and review this
                    pending request at the earliest opportunity.
                  </p>

                  <p style="font-size:12px;color:#8793a2;line-height:1.6;
                            margin-top:25px;">
                    This is an automated notification from the Smart Leave
                    Management System. Please do not reply to this email.
                  </p>

                </td>
              </tr>

              <tr>
                <td style="background:#172b4d;padding:18px;text-align:center;">
                  <p style="margin:0;color:#dce6f5;font-size:11px;">
                    SMART LEAVE MANAGEMENT SYSTEM
                  </p>
                  <p style="margin:6px 0 0;color:#aabbd2;font-size:10px;">
                    Automated Leave &amp; Absence Notifications
                  </p>
                </td>
              </tr>

            </table>
          </td>
        </tr>
      </table>
    </body>
    </html>
    """

    text_body = f"""
SMART LEAVE - 48-HOUR RESPONSE OVERDUE

{message}

LEAVE REQUEST DETAILS
Employee: {employee_name}
Employee ID: {employee_id}
Request ID: {request_id}
Leave type: {leave_type}
Start date: {start_date}
End date: {end_date}
Duration: {total_days} days
Status: {status}

Please access the Smart Leave portal and review this pending request.

This is an automated notification. Please do not reply.
"""

    ses.send_email(
        Source=SENDER_EMAIL,
        Destination={"ToAddresses": [recipient]},
        Message={
            "Subject": {
                "Data": subject,
                "Charset": "UTF-8"
            },
            "Body": {
                "Html": {
                    "Data": html_body,
                    "Charset": "UTF-8"
                },
                "Text": {
                    "Data": text_body,
                    "Charset": "UTF-8"
                }
            }
        }
    )



def notify(request, stage, manager_email, marker):
    if stage == "MANAGER":
        recipients = [manager_email, HR_EMAIL]
        subject = "Smart Leave: Manager response overdue"
        message = (
            "This leave request has remained pending with the manager "
            "for more than 48 hours. HR has also been notified."
        )
    else:
        recipients = [HR_EMAIL, manager_email]
        subject = "Smart Leave: HR response overdue"
        message = (
            "This leave request has remained pending with HR "
            "for more than 48 hours. The manager has also been notified."
        )

    recipients = list(set(r for r in recipients if r))

    timestamp = datetime.now(timezone.utc).isoformat()

    # Claim the notification to prevent duplicate emails.
    try:
        requests_table.update_item(
            Key={
                "employee_id": request["employee_id"],
                "request_id": request["request_id"]
            },
            UpdateExpression="SET #m = :t",
            ConditionExpression="attribute_not_exists(#m)",
            ExpressionAttributeNames={"#m": marker},
            ExpressionAttributeValues={":t": timestamp}
        )
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return "Already notified"
        raise

    try:
        # Send one personalized email to each recipient.
        for recipient in recipients:
            send_email(recipient, subject, message, request)

        # Publish notification event to the existing SNS topic.
        sns.publish(
            TopicArn=SNS_TOPIC_ARN,
            Subject=subject,
            Message=json.dumps({
                "event_type": "LEAVE_48_HOUR_ESCALATION",
                "stage": stage,
                "request_id": request["request_id"],
                "employee_id": request["employee_id"],
                "status": request["status"],
                "recipients": recipients
            })
        )

        return "Notification sent"

    except Exception:
        # Permit a retry if notification delivery fails.
        requests_table.update_item(
            Key={
                "employee_id": request["employee_id"],
                "request_id": request["request_id"]
            },
            UpdateExpression="REMOVE #m",
            ConditionExpression="#m = :t",
            ExpressionAttributeNames={"#m": marker},
            ExpressionAttributeValues={":t": timestamp}
        )
        raise


def process_request(request):
    status = request.get("status")

    if status == "PENDING":
        timestamp_field = "created_at"
        marker = "manager_escalation_sent_at"
        stage = "MANAGER"

    elif status == "PENDING_HR_REVIEW":
        timestamp_field = "manager_approved_at"
        marker = "hr_escalation_sent_at"
        stage = "HR"

    else:
        return "Not pending"

    started_at = parse_timestamp(request.get(timestamp_field))

    if not started_at:
        return "Missing timestamp"

    deadline = started_at + timedelta(hours=TIMEOUT_HOURS)

    if datetime.now(timezone.utc) < deadline:
        return "Within deadline"

    manager_email = get_manager_email(request.get("manager_id"))

    if not manager_email:
        return "Manager email missing"

    return notify(request, stage, manager_email, marker)


def lambda_handler(event, context):
    checked = 0
    notified = 0
    last_key = None

    while True:
        params = {}

        if last_key:
            params["ExclusiveStartKey"] = last_key

        response = requests_table.scan(**params)

        for request in response.get("Items", []):
            checked += 1

            result = process_request(request)

            if result == "Notification sent":
                notified += 1

        last_key = response.get("LastEvaluatedKey")

        if not last_key:
            break

    return {
        "statusCode": 200,
        "body": json.dumps({
            "message": "48-hour check completed",
            "requests_checked": checked,
            "notifications_sent": notified
        })
    }
