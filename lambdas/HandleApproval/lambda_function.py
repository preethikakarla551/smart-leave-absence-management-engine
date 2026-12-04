import json
import os
from datetime import date, datetime, timezone

import boto3
from boto3.dynamodb.conditions import Attr, Key

dynamodb = boto3.resource("dynamodb")
dynamodb_client = boto3.client("dynamodb")

requests_table = dynamodb.Table(os.environ["LEAVE_REQUESTS_TABLE"])
employees_table = dynamodb.Table(os.environ["EMPLOYEES_TABLE"])
balances_table = dynamodb.Table(os.environ["LEAVE_BALANCES_TABLE"])
config_table = dynamodb.Table(os.environ["LEAVE_TYPE_CONFIG_TABLE"])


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
        return json.loads(body) if body else {}

    return body


def weekdays_between(start_date, end_date):
    """Return weekdays from Monday through Friday, inclusive."""
    weekdays = []
    current_day = start_date

    while current_day <= end_date:
        if current_day.weekday() < 5:
            weekdays.append(current_day)

        current_day = date.fromordinal(current_day.toordinal() + 1)

    return weekdays


def query_all(table, **kwargs):
    """Retrieve every page returned by a DynamoDB query."""
    items = []

    while True:
        result = table.query(**kwargs)
        items.extend(result.get("Items", []))

        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break

        kwargs["ExclusiveStartKey"] = last_key

    return items


def normalize_role(role):
    return str(role or "").strip().upper().replace("_", " ").replace("-", " ")


def get_api_gateway_approver(event):
    """Authenticate an API Gateway caller using its verified Cognito JWT claims."""
    claims = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("jwt", {})
        .get("claims", {})
    )
    cognito_sub = claims.get("sub")

    if not cognito_sub:
        return None, response(401, {"message": "Unauthorized."})

    result = employees_table.query(
        IndexName="CognitoSubIndex",
        KeyConditionExpression=Key("cognito_sub").eq(cognito_sub),
        Limit=2
    )
    matches = result.get("Items", [])

    if len(matches) != 1:
        return None, response(403, {
            "message": "Approver account is not uniquely linked."
        })

    approver = matches[0]
    approver_id = approver.get("employee_id")
    role_value = normalize_role(approver.get("role"))

    if not approver_id:
        return None, response(403, {
            "message": "Approver employee record is incomplete."
        })

    if role_value == "MANAGER":
        approver_role = "MANAGER"
    elif role_value in {
        "HR",
        "HR ADMIN",
        "HR ADMINISTRATOR",
        "HR MANAGER"
    }:
        approver_role = "HR"
    else:
        return None, response(403, {
            "message": "You are not authorized to approve leave."
        })

    return {
        "approver_id": approver_id,
        "approver_role": approver_role
    }, None


def get_workflow_approver(event, decision):
    """Read the approver identity from a callback result already accepted by the workflow."""
    approver_role_value = normalize_role(decision.get("approverRole"))

    if approver_role_value == "MANAGER":
        approver_role = "MANAGER"
    elif approver_role_value in {
        "HR",
        "HR ADMIN",
        "HR ADMINISTRATOR",
        "HR MANAGER"
    }:
        approver_role = "HR"
    else:
        return None, response(403, {
            "message": "Workflow approver role is invalid."
        })

    approver_id = str(decision.get("approverId", "")).strip()

    # Email links are authorized by their signed Step Functions task token.
    # Resolve the real approver ID from the trusted workflow input.
    if approver_id == "EMAIL_LINK":
        if approver_role == "MANAGER":
            approver_id = str(event.get("managerId", "")).strip()
        else:
            approver_id = str(event.get("hrId", "")).strip()

    if not approver_id:
        return None, response(400, {
            "message": "Workflow input is missing the approver ID."
        })

    return {
        "approver_id": approver_id,
        "approver_role": approver_role
    }, None


def lambda_handler(event, context):
    try:
        try:
            body = parse_body(event)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return response(400, {
                "message": "Request body must contain valid JSON."
            })

        if not isinstance(body, dict):
            return response(400, {
                "message": "Request body must be a JSON object."
            })

        # Step Functions passes the verified callback result in one of these fields.
        workflow_decision = (
            event.get("managerDecision")
            or event.get("hrDecision")
        )

        if isinstance(workflow_decision, dict):
            request_id = str(event.get("requestId", "")).strip()
            decision_status = normalize_role(workflow_decision.get("status"))

            if decision_status == "APPROVED":
                action = "APPROVE"
            elif decision_status == "REJECTED":
                action = "REJECT"
            else:
                return response(400, {
                    "message": "Workflow decision status is invalid."
                })

            approver, error_response = get_workflow_approver(
                event,
                workflow_decision
            )
            if error_response:
                return error_response

            approver_id = approver["approver_id"]
            approver_role = approver["approver_role"]

            comments = workflow_decision.get("comments", "")
            if not isinstance(comments, str):
                return response(400, {
                    "message": "Comments must be text."
                })
            comments = comments.strip()

        else:
            # API Gateway calls must carry a valid Cognito JWT.
            approver, error_response = get_api_gateway_approver(event)
            if error_response:
                return error_response

            approver_id = approver["approver_id"]
            approver_role = approver["approver_role"]

            path_parameters = event.get("pathParameters") or {}
            request_id = (
                path_parameters.get("request_id")
                or body.get("requestId")
                or body.get("request_id")
                or ""
            )
            request_id = str(request_id).strip()

            action = body.get("action", "")
            if not isinstance(action, str):
                return response(400, {
                    "message": "Action must be APPROVE or REJECT."
                })
            action = action.strip().upper()

            comments = body.get("comments", "")
            if not isinstance(comments, str):
                return response(400, {
                    "message": "Comments must be text."
                })
            comments = comments.strip()

        if not request_id or not approver_id:
            return response(400, {
                "message": "Request ID and approver ID are required."
            })

        if action not in {"APPROVE", "REJECT"}:
            return response(400, {
                "message": "Action must be APPROVE or REJECT."
            })

        # Find the request in the correct approval queue.
        if approver_role == "MANAGER":
            matching_items = query_all(
                requests_table,
                IndexName="ManagerQueue",
                KeyConditionExpression=Key("manager_id").eq(approver_id),
                FilterExpression=Attr("request_id").eq(request_id)
            )

            if not matching_items:
                return response(403, {
                    "message": "This request is not assigned to this manager."
                })

            request = matching_items[0]

        else:
            matching_items = query_all(
                requests_table,
                IndexName="HRQueue",
                KeyConditionExpression=Key("hr_queue_pk").eq("HR"),
                FilterExpression=Attr("request_id").eq(request_id)
            )

            if not matching_items:
                return response(404, {
                    "message": "This request is not in the HR approval queue."
                })

            request = matching_items[0]

        employee_id = request.get("employee_id")
        current_status = request.get("status")

        if not employee_id or not current_status:
            return response(500, {
                "message": "Leave request record is incomplete."
            })

        # Verify that a manager is assigned to this employee.
        if approver_role == "MANAGER":
            employee_result = employees_table.get_item(
                Key={"employee_id": employee_id}
            )
            employee = employee_result.get("Item")

            if not employee or employee.get("manager_id") != approver_id:
                return response(403, {
                    "message": (
                        "You are not authorized to approve "
                        "this employee's request."
                    )
                })

            if current_status != "PENDING":
                return response(409, {
                    "message": (
                        "This request is no longer awaiting "
                        "manager approval."
                    ),
                    "current_status": current_status
                })

        elif current_status != "PENDING_HR_REVIEW":
            return response(409, {
                "message": "This request is not awaiting HR approval.",
                "current_status": current_status
            })

        # Reject the request and release its weekday locks atomically.
        if action == "REJECT":
            try:
                start_date = date.fromisoformat(request["start_date"])
                end_date = date.fromisoformat(request["end_date"])
            except (KeyError, ValueError):
                return response(400, {
                    "message": "The request has invalid dates."
                })

            business_days = weekdays_between(start_date, end_date)

            if len(business_days) < 1 or len(business_days) > 98:
                return response(400, {
                    "message": "The request has an invalid date range."
                })

            now = datetime.now(timezone.utc).isoformat()

            transaction_items = [{
                "Update": {
                    "TableName": os.environ["LEAVE_REQUESTS_TABLE"],
                    "Key": {
                        "employee_id": {"S": employee_id},
                        "request_id": {"S": request_id}
                    },
                    "UpdateExpression": (
                        "SET #st = :rejected, "
                        "updated_at = :updated, "
                        "approver_id = :approver, "
                        "approver_role = :role, "
                        "approval_comments = :comments "
                        "REMOVE hr_queue_pk, hr_queue_key, manager_queue_key"
                    ),
                    "ConditionExpression": "#st = :expected",
                    "ExpressionAttributeNames": {
                        "#st": "status"
                    },
                    "ExpressionAttributeValues": {
                        ":rejected": {"S": "REJECTED"},
                        ":updated": {"S": now},
                        ":approver": {"S": approver_id},
                        ":role": {"S": approver_role},
                        ":comments": {"S": comments},
                        ":expected": {"S": current_status}
                    }
                }
            }]

            for current_day in business_days:
                transaction_items.append({
                    "Delete": {
                        "TableName": os.environ["LEAVE_DATE_LOCKS_TABLE"],
                        "Key": {
                            "employee_id": {"S": employee_id},
                            "date_key": {"S": current_day.isoformat()}
                        },
                        "ConditionExpression": (
                            "attribute_not_exists(request_id) "
                            "OR request_id = :request_id"
                        ),
                        "ExpressionAttributeValues": {
                            ":request_id": {"S": request_id}
                        }
                    }
                })

            try:
                dynamodb_client.transact_write_items(
                    TransactItems=transaction_items
                )
            except dynamodb_client.exceptions.TransactionCanceledException:
                return response(409, {
                    "message": (
                        "The request changed or its date locks could "
                        "not be released. Refresh and try again."
                    )
                })

            return response(200, {
                "message": "Leave request rejected.",
                "request_id": request_id,
                "status": "REJECTED"
            })

        # Load leave type rules from the configuration table.
        leave_type = request.get("leave_type")
        if not leave_type:
            return response(500, {
                "message": "Leave request is missing its leave type."
            })

        config_result = config_table.get_item(
            Key={"leave_type_id": leave_type}
        )
        leave_config = config_result.get("Item")

        if not leave_config:
            return response(500, {
                "message": "Leave type configuration not found."
            })

        is_unlimited = leave_config.get("is_unlimited", False)
        if not isinstance(is_unlimited, bool):
            return response(500, {
                "message": "Leave type configuration has invalid is_unlimited."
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
            hr_threshold = int(threshold)
            total_days = int(request["total_days"])
        except (KeyError, TypeError, ValueError):
            return response(500, {
                "message": "Leave request or configuration is invalid."
            })

        if hr_threshold < 0 or total_days < 1:
            return response(500, {
                "message": "Leave request or configuration is invalid."
            })

        # A long manager-approved request waits for HR approval.
        if approver_role == "MANAGER" and total_days > hr_threshold:
            now = datetime.now(timezone.utc).isoformat()

            try:
                requests_table.update_item(
                    Key={
                        "employee_id": employee_id,
                        "request_id": request_id
                    },
                    UpdateExpression=(
                        "SET #st = :pending_hr, "
                        "hr_queue_pk = :hr_pk, "
                        "hr_queue_key = :hr_key, "
                        "manager_approved_at = :approved_at, "
                        "manager_comments = :comments"
                    ),
                    ConditionExpression=Attr("status").eq("PENDING"),
                    ExpressionAttributeNames={
                        "#st": "status"
                    },
                    ExpressionAttributeValues={
                        ":pending_hr": "PENDING_HR_REVIEW",
                        ":hr_pk": "HR",
                        ":hr_key": f"PENDING#{now}#{request_id}",
                        ":approved_at": now,
                        ":comments": comments
                    }
                )
            except dynamodb_client.exceptions.ConditionalCheckFailedException:
                return response(409, {
                    "message": "The request was already processed."
                })

            return response(200, {
                "message": (
                    "Manager approved the request. "
                    "It has been forwarded to HR."
                ),
                "request_id": request_id,
                "status": "PENDING_HR_REVIEW"
            })

        # Final approval: update the request, balance, and calendar atomically.
        try:
            start_date = date.fromisoformat(request["start_date"])
            end_date = date.fromisoformat(request["end_date"])
        except (KeyError, ValueError):
            return response(400, {
                "message": "The request has invalid dates."
            })

        if start_date.year != end_date.year or end_date < start_date:
            return response(400, {
                "message": "The request has an invalid date range."
            })

        business_days = weekdays_between(start_date, end_date)

        if len(business_days) != total_days:
            return response(400, {
                "message": "The request duration does not match its weekdays."
            })

        now = datetime.now(timezone.utc).isoformat()

        transaction_items = [{
            "Update": {
                "TableName": os.environ["LEAVE_REQUESTS_TABLE"],
                "Key": {
                    "employee_id": {"S": employee_id},
                    "request_id": {"S": request_id}
                },
                "UpdateExpression": (
                    "SET #st = :approved, "
                    "updated_at = :updated, "
                    "final_approver_id = :approver, "
                    "final_approver_role = :role, "
                    "approval_comments = :comments "
                    "REMOVE hr_queue_pk, hr_queue_key, manager_queue_key"
                ),
                "ConditionExpression": "#st = :expected",
                "ExpressionAttributeNames": {
                    "#st": "status"
                },
                "ExpressionAttributeValues": {
                    ":approved": {"S": "APPROVED"},
                    ":updated": {"S": now},
                    ":approver": {"S": approver_id},
                    ":role": {"S": approver_role},
                    ":comments": {"S": comments},
                    ":expected": {"S": current_status}
                }
            }
        }]

        balance_key = f"{leave_type}#{start_date.year}"

        if is_paid:
            transaction_items.append({
                "Update": {
                    "TableName": os.environ["LEAVE_BALANCES_TABLE"],
                    "Key": {
                        "employee_id": {"S": employee_id},
                        "balance_key": {"S": balance_key}
                    },
                    "UpdateExpression": (
                        "SET available = available - :days "
                        "ADD used :days"
                    ),
                    "ConditionExpression": "available >= :days",
                    "ExpressionAttributeValues": {
                        ":days": {"N": str(total_days)}
                    }
                }
            })

        employee_result = employees_table.get_item(
            Key={"employee_id": employee_id}
        )
        employee = employee_result.get("Item", {})

        for current_day in business_days:
            month_key = current_day.strftime("%Y-%m")
            absence_key = f"{current_day.isoformat()}#{employee_id}"

            absence_item = {
                "month_key": month_key,
                "absence_key": absence_key,
                "employee_id": employee_id,
                "employee_name": employee.get("employee_name", ""),
                "leave_type": leave_type,
                "request_id": request_id,
                "date": current_day.isoformat()
            }

            transaction_items.append({
                "Put": {
                    "TableName": os.environ["TEAM_ABSENCES_TABLE"],
                    "Item": {
                        key: {"S": value}
                        for key, value in absence_item.items()
                    },
                    "ConditionExpression": (
                        "attribute_not_exists(month_key) "
                        "AND attribute_not_exists(absence_key)"
                    )
                }
            })

        if len(transaction_items) > 100:
            return response(400, {
                "message": (
                    "This leave period is too long for one "
                    "approval transaction."
                )
            })

        try:
            dynamodb_client.transact_write_items(
                TransactItems=transaction_items
            )
        except dynamodb_client.exceptions.TransactionCanceledException:
            return response(409, {
                "message": (
                    "Approval could not be completed. The request may "
                    "already be processed, the balance may have changed, "
                    "or a calendar conflict exists."
                )
            })

        return response(200, {
            "message": "Leave request finally approved.",
            "request_id": request_id,
            "status": "APPROVED",
            "days_deducted": total_days if is_paid else 0,
            "leave_type": leave_type,
            "calendar_records_created": total_days
        })

    except Exception as error:
        print("HandleApproval error type:", type(error).__name__)
        return response(500, {
            "message": "Internal server error."
        })