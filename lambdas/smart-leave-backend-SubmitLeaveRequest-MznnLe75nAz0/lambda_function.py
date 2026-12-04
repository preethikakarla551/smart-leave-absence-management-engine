
import json
import os
import uuid
import boto3
from datetime import date, datetime, timezone
from boto3.dynamodb.conditions import Key, Attr

# DynamoDB connection
dynamodb = boto3.resource("dynamodb")

employees_table = dynamodb.Table(os.environ["EMPLOYEES_TABLE"])
requests_table = dynamodb.Table(os.environ["LEAVE_REQUESTS_TABLE"])
balances_table = dynamodb.Table(os.environ["LEAVE_BALANCES_TABLE"])
config_table = dynamodb.Table(os.environ["LEAVE_TYPE_CONFIG_TABLE"])

ALLOWED_LEAVE_TYPES = {"CASUAL", "SICK", "EARNED", "UNPAID"}
OVERLAP_STATUSES = {"PENDING", "PENDING_HR_REVIEW", "APPROVED"}


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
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
    """Retrieve all leave requests belonging to one employee."""
    items = []
    query_args = {
        "KeyConditionExpression": Key("employee_id").eq(employee_id)
    }

    while True:
        result = requests_table.query(**query_args)
        items.extend(result.get("Items", []))

        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break

        query_args["ExclusiveStartKey"] = last_key

    return items


def lambda_handler(event, context):

    try:
        # 1. Read the employee's application
        body = parse_body(event)

        employee_id = body.get("employee_id", "").strip()
        leave_type = body.get("leave_type", "").strip().upper()
        start_date_text = body.get("start_date", "").strip()
        end_date_text = body.get("end_date", "").strip()
        reason = body.get("reason", "").strip()

        if not all([
            employee_id,
            leave_type,
            start_date_text,
            end_date_text,
            reason
        ]):
            return response(400, {
                "message": "All fields are required."
            })

        # 2. Validate leave type
        if leave_type not in ALLOWED_LEAVE_TYPES:
            return response(400, {
                "message": "Invalid leave type.",
                "allowed_types": sorted(ALLOWED_LEAVE_TYPES)
            })

        # 3. Validate dates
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

        # Current balance records are maintained by calendar year.
        # Keep this first implementation within one calendar year.
        if start_date.year != end_date.year:
            return response(400, {
                "message": "Please submit separate applications for different calendar years."
            })

        # Count calendar days, including both start and end dates.
        total_days = (end_date - start_date).days + 1

        # 4. Check whether employee exists
        employee_result = employees_table.get_item(
            Key={"employee_id": employee_id}
        )

        employee = employee_result.get("Item")

        if not employee:
            return response(404, {
                "message": "Employee not found."
            })

        manager_id = employee.get("manager_id")

        if not manager_id:
            return response(400, {
                "message": "No manager is assigned to this employee."
            })

        # 5. Check leave type configuration
        config_result = config_table.get_item(
            Key={"leave_type_id": leave_type}
        )

        leave_config = config_result.get("Item")

        if not leave_config:
            return response(400, {
                "message": "Leave type configuration not found."
            })

        # 6. Check available balance for paid leave
        available_balance = None
        balance_key = f"{leave_type}#{start_date.year}"

        if leave_type != "UNPAID":

            balance_result = balances_table.get_item(
                Key={
                    "employee_id": employee_id,
                    "balance_key": balance_key
                }
            )

            balance = balance_result.get("Item")

            if not balance:
                return response(404, {
                    "message": "Leave balance record not found.",
                    "balance_key": balance_key
                })

            available_balance = int(balance.get("available", 0))

            if available_balance < total_days:
                return response(400, {
                    "message": "Insufficient leave balance.",
                    "available_days": available_balance,
                    "requested_days": total_days,
                    "suggestion": "You may submit a separate UNPAID leave application if you wish to use LOP."
                })

        # 7. Check for overlapping applications
        existing_requests = get_all_employee_requests(employee_id)

        for existing in existing_requests:

            if existing.get("status") not in OVERLAP_STATUSES:
                continue

            existing_start = date.fromisoformat(
                existing["start_date"]
            )
            existing_end = date.fromisoformat(
                existing["end_date"]
            )

            overlaps = (
                start_date <= existing_end
                and end_date >= existing_start
            )

            if overlaps:
                return response(409, {
                    "message": "You already have a pending or approved leave application for overlapping dates.",
                    "conflicting_request_id": existing.get("request_id"),
                    "conflicting_start_date": existing.get("start_date"),
                    "conflicting_end_date": existing.get("end_date")
                })

        # 8. Generate a unique request ID
        request_id = "LR-" + uuid.uuid4().hex[:8].upper()

        created_at = datetime.now(timezone.utc).isoformat()

        hr_approval_days = int(
            leave_config.get("requires_hr_approval_days", 5)
        )

        requires_hr_approval = total_days > hr_approval_days

        manager_queue_key = (
            f"PENDING#{created_at}#{request_id}"
        )

        # 9. Prepare the leave request item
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

        # 10. Save the application
        requests_table.put_item(
            Item=request_item,
            ConditionExpression=(
                Attr("request_id").not_exists()
            )
        )

        # 11. Return success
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
            "requires_hr_approval_after_manager_review": requires_hr_approval
        })

    except Exception as error:
        print("Error submitting leave request:", str(error))

        return response(500, {
            "message": "Internal server error.",
            "error": str(error)
        })
