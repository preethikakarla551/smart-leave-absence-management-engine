import json
import os
import uuid
import boto3
from datetime import date, datetime, timezone
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

dynamodb = boto3.resource("dynamodb")
dynamodb_client = boto3.client("dynamodb")
stepfunctions = boto3.client("stepfunctions")
serializer = TypeSerializer()

employees_table = dynamodb.Table(os.environ["EMPLOYEES_TABLE"])
requests_table = dynamodb.Table(os.environ["LEAVE_REQUESTS_TABLE"])
balances_table = dynamodb.Table(os.environ["LEAVE_BALANCES_TABLE"])
config_table = dynamodb.Table(os.environ["LEAVE_TYPE_CONFIG_TABLE"])
date_locks_table = dynamodb.Table(os.environ["LEAVE_DATE_LOCKS_TABLE"])

OVERLAP_STATUSES = {"PENDING", "PENDING_HR_REVIEW", "APPROVED"}


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "https://d2a9x7dvtwdsno.cloudfront.net",
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Access-Control-Allow-Methods": "OPTIONS,POST"
        },
        "body": json.dumps(body)
    }


def parse_body(event):
    body = event.get("body", {})
    if isinstance(body, str):
        return json.loads(body)
    return body


def get_all_employee_requests(employee_id):
    items = []
    query_args = {
        "KeyConditionExpression": Key("employee_id").eq(employee_id),
        "ConsistentRead": True
    }

    while True:
        result = requests_table.query(**query_args)
        items.extend(result.get("Items", []))

        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break

        query_args["ExclusiveStartKey"] = last_key

    return items


def count_weekdays(start_date, end_date):
    total = 0
    current_day = start_date

    while current_day <= end_date:
        if current_day.weekday() < 5:
            total += 1
        current_day = date.fromordinal(current_day.toordinal() + 1)

    return total


def lambda_handler(event, context):
    try:
        try:
            body = parse_body(event)
        except (json.JSONDecodeError, TypeError):
            return response(400, {
                "message": "Request body must contain valid JSON."
            })

        if not isinstance(body, dict):
            return response(400, {
                "message": "Request body must be a JSON object."
            })

        claims = (
            event.get("requestContext", {})
            .get("authorizer", {})
            .get("jwt", {})
            .get("claims", {})
        )
        cognito_sub = claims.get("sub")

        if not cognito_sub:
            return response(401, {"message": "Unauthorized."})

        leave_type = body.get("leave_type")
        start_date_text = body.get("start_date")
        end_date_text = body.get("end_date")
        reason = body.get("reason")

        if not all(isinstance(value, str) for value in [
            leave_type, start_date_text, end_date_text, reason
        ]):
            return response(400, {
                "message": "Leave type, dates, and reason are required."
            })

        leave_type = leave_type.strip().upper()
        start_date_text = start_date_text.strip()
        end_date_text = end_date_text.strip()
        reason = reason.strip()

        if not all([leave_type, start_date_text, end_date_text, reason]):
            return response(400, {
                "message": "Leave type, dates, and reason are required."
            })

        employee_result = employees_table.query(
            IndexName="CognitoSubIndex",
            KeyConditionExpression=Key("cognito_sub").eq(cognito_sub),
            Limit=2
        )
        matching_employees = employee_result.get("Items", [])

        if not matching_employees:
            return response(403, {
                "message": "Employee account is not linked."
            })

        if len(matching_employees) > 1:
            return response(500, {
                "message": "Employee identity mapping is not unique."
            })

        employee = matching_employees[0]
        employee_id = employee.get("employee_id")

        if not employee_id:
            return response(500, {
                "message": "Employee record is incomplete."
            })

        manager_id = employee.get("manager_id")
        if not manager_id:
            return response(400, {
                "message": "No manager is assigned to this employee."
            })

        # The state machine needs an email address to notify the manager.
        manager_result = employees_table.get_item(
            Key={"employee_id": manager_id}
        )
        manager = manager_result.get("Item")
        manager_email = (manager or {}).get("employee_email")

        if not manager_email:
            return response(400, {
                "message": "The assigned manager has no email in the employees table."
            })

        try:
            start_date = date.fromisoformat(start_date_text)
            end_date = date.fromisoformat(end_date_text)
        except ValueError:
            return response(400, {
                "message": "Dates must use YYYY-MM-DD format."
            })

        if end_date < start_date:
            return response(400, {
                "message": "End date cannot be before start date."
            })

        if start_date.year != end_date.year:
            return response(400, {
                "message": (
                    "Please submit separate applications "
                    "for different calendar years."
                )
            })

        total_days = count_weekdays(start_date, end_date)

        if total_days == 0:
            return response(400, {
                "message": "The selected dates contain no weekdays."
            })

        if total_days > 98:
            return response(400, {
                "message": (
                    "This leave period is too long to submit "
                    "in one transaction."
                )
            })

        config_result = config_table.get_item(
            Key={"leave_type_id": leave_type}
        )
        leave_config = config_result.get("Item")

        if not leave_config:
            return response(400, {
                "message": "Leave type configuration not found."
            })

        is_unlimited = leave_config.get("is_unlimited", False)

        if not isinstance(is_unlimited, bool):
            return response(500, {
                "message": (
                    "Leave type configuration has an invalid "
                    "is_unlimited setting."
                )
            })

        is_paid = not is_unlimited

        threshold = leave_config.get("requires_hr_approval_days")
        if threshold is None:
            return response(500, {
                "message": (
                    "Leave type configuration is missing "
                    "its HR approval threshold."
                )
            })

        try:
            hr_approval_days = int(threshold)
        except (TypeError, ValueError):
            return response(500, {
                "message": "Leave type HR approval threshold is invalid."
            })

        if hr_approval_days < 0:
            return response(500, {
                "message": "Leave type HR approval threshold is invalid."
            })

        available_balance = None
        balance_key = f"{leave_type}#{start_date.year}"

        if is_paid:
            balance_result = balances_table.get_item(
                Key={
                    "employee_id": employee_id,
                    "balance_key": balance_key
                }
            )
            balance = balance_result.get("Item")

            if not balance:
                return response(404, {
                    "message": "Leave balance record not found."
                })

            available_balance = int(balance.get("available", 0))

            if available_balance < total_days:
                return response(400, {
                    "message": "Insufficient leave balance.",
                    "available_days": available_balance,
                    "requested_days": total_days
                })

        existing_requests = get_all_employee_requests(employee_id)

        for existing in existing_requests:
            if existing.get("status") not in OVERLAP_STATUSES:
                continue

            try:
                existing_start = date.fromisoformat(existing["start_date"])
                existing_end = date.fromisoformat(existing["end_date"])
            except (KeyError, ValueError):
                continue

            overlap_start = max(start_date, existing_start)
            overlap_end = min(end_date, existing_end)

            if overlap_start <= overlap_end:
                if count_weekdays(overlap_start, overlap_end) > 0:
                    return response(409, {
                        "message": (
                            "You already have a pending or approved "
                            "leave application for overlapping weekdays."
                        ),
                        "conflicting_request_id": existing.get("request_id"),
                        "conflicting_start_date": existing.get("start_date"),
                        "conflicting_end_date": existing.get("end_date")
                    })

        request_id = "LR-" + uuid.uuid4().hex.upper()
        created_at = datetime.now(timezone.utc).isoformat()
        requires_hr_approval = total_days > hr_approval_days
        manager_queue_key = f"PENDING#{created_at}#{request_id}"

        request_item = {
            "employee_id": employee_id,
            "request_id": request_id,
            "manager_id": manager_id,
            "employee_name": employee.get("employee_name", ""),
            "employee_email": employee.get("employee_email", ""),
            "leave_type": leave_type,
            "start_date": start_date_text,
            "end_date": end_date_text,
            "total_days": total_days,
            "reason": reason,
            "status": "PENDING",
            "created_at": created_at,
            "manager_queue_key": manager_queue_key,
            "requires_hr_approval": requires_hr_approval
        }

        transaction_items = []
        current_day = start_date

        while current_day <= end_date:
            if current_day.weekday() < 5:
                lock_item = {
                    "employee_id": employee_id,
                    "date_key": current_day.isoformat(),
                    "request_id": request_id
                }

                transaction_items.append({
                    "Put": {
                        "TableName": date_locks_table.name,
                        "Item": {
                            key: serializer.serialize(value)
                            for key, value in lock_item.items()
                        },
                        "ConditionExpression": (
                            "attribute_not_exists(employee_id)"
                        )
                    }
                })

            current_day = date.fromordinal(current_day.toordinal() + 1)

        transaction_items.append({
            "Put": {
                "TableName": requests_table.name,
                "Item": {
                    key: serializer.serialize(value)
                    for key, value in request_item.items()
                },
                "ConditionExpression": "attribute_not_exists(employee_id)"
            }
        })

        try:
            dynamodb_client.transact_write_items(
                TransactItems=transaction_items
            )
        except ClientError as error:
            error_code = error.response.get("Error", {}).get("Code")

            if error_code == "TransactionCanceledException":
                return response(409, {
                    "message": (
                        "One or more requested weekdays are already reserved "
                        "by another pending or approved leave request."
                    )
                })

            raise

        # Start the approval workflow only after DynamoDB has saved the request.
        workflow_input = {
            "requestId": request_id,
            "employeeId": employee_id,
            "managerId": manager_id,
            "managerEmail": manager_email,
            "hrEmail": os.environ["HR_EMAIL"],
            "hrId": os.environ["HR_ID"],
            "startDate": start_date_text,
            "endDate": end_date_text,
            "totalDays": total_days,
            "leaveType": leave_type
        }

        try:
            execution = stepfunctions.start_execution(
                stateMachineArn=os.environ["STATE_MACHINE_ARN"],
                name=request_id,
                input=json.dumps(workflow_input)
            )
        except Exception as error:
            print("Step Functions start error:", str(error))
            return response(500, {
                "message": (
                    "The leave request was saved, but its approval workflow "
                    "could not be started. Contact the administrator."
                ),
                "request_id": request_id
            })

        return response(201, {
            "message": "Leave application submitted successfully.",
            "request_id": request_id,
            "employee_id": employee_id,
            "leave_type": leave_type,
            "start_date": start_date_text,
            "end_date": end_date_text,
            "total_days": total_days,
            "status": "PENDING",
            "available_balance": available_balance,
            "requires_hr_approval_after_manager_review": requires_hr_approval,
            "workflow_execution_arn": execution.get("executionArn")
        })

    except Exception as error:
        print("SubmitLeaveRequest error type:", type(error).__name__)
        return response(500, {
            "message": "Internal server error."
        })