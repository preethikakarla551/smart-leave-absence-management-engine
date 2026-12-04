import base64
import hashlib
import hmac
import json
import os
import time
from html import escape

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

sf_client = boto3.client("stepfunctions")
ssm_client = boto3.client("ssm")
dynamodb = boto3.resource("dynamodb")

SECRET_PARAM_NAME = os.environ.get(
    "SECRET_PARAM_NAME",
    "/leave_app/hmac_secret"
)
WORKFLOW_TASKS_TABLE = os.environ["WORKFLOW_TASKS_TABLE"]
EMPLOYEES_TABLE = os.environ["EMPLOYEES_TABLE"]
COGNITO_SUB_INDEX = os.environ.get(
    "COGNITO_SUB_INDEX",
    "CognitoSubIndex"
)
PORTAL_ORIGIN = "https://d2a9x7dvtwdsno.cloudfront.net"

tasks_table = dynamodb.Table(WORKFLOW_TASKS_TABLE)
employees_table = dynamodb.Table(EMPLOYEES_TABLE)


def get_hmac_secret():
    result = ssm_client.get_parameter(
        Name=SECRET_PARAM_NAME,
        WithDecryption=True
    )
    return result["Parameter"]["Value"]


def verify_signature(secret, task_token, action, provided_signature):
    message = f"{task_token}:{action}".encode("utf-8")
    expected_signature = hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(expected_signature, provided_signature)


def get_http_method(event):
    return (
        event.get("requestContext", {})
        .get("http", {})
        .get("method")
        or event.get("httpMethod", "")
    ).upper()


def parse_json_body(event):
    body = event.get("body") or {}

    if isinstance(body, str):
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body).decode("utf-8")
        body = json.loads(body) if body else {}

    return body


def json_response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": PORTAL_ORIGIN,
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Access-Control-Allow-Methods": "OPTIONS,GET,POST"
        },
        "body": json.dumps(body)
    }


def html_response(status_code, title, message):
    color = "#137c69" if status_code == 200 else "#b42318"
    page = f"""<!doctype html>
<html>
<head>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)}</title>
  <style>
    body {{ font-family: Arial, sans-serif; background:#f4f6f8;
           text-align:center; padding:48px 16px; }}
    .card {{ background:white; max-width:480px; margin:auto; padding:28px;
             border-radius:12px; box-shadow:0 4px 18px #0001; }}
    h1 {{ color:{color}; font-size:24px; }}
    p {{ color:#4a5568; line-height:1.5; }}
  </style>
</head>
<body>
  <main class="card">
    <h1>{escape(title)}</h1>
    <p>{escape(message)}</p>
  </main>
</body>
</html>"""

    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": page
    }


def find_approver(cognito_sub):
    result = employees_table.query(
        IndexName=COGNITO_SUB_INDEX,
        KeyConditionExpression=Key("cognito_sub").eq(cognito_sub),
        Limit=2
    )
    matches = result.get("Items", [])

    if len(matches) != 1:
        return None

    return matches[0]


def get_task_item(request_id, approval_stage):
    result = tasks_table.get_item(
        Key={
            "request_id": request_id,
            "approval_stage": approval_stage
        },
        ConsistentRead=True
    )
    return result.get("Item")


def send_step_functions_decision(
    task_token,
    action,
    approval_stage,
    approver_id,
    approver_role,
    comments
):
    status = "APPROVED" if action == "approve" else "REJECTED"

    decision = {
        "status": status,
        "actionBy": approver_role.title(),
        "approverId": approver_id,
        "approverRole": approver_role,
        "approvalStage": approval_stage,
        "comments": comments
    }

    if action == "approve":
        sf_client.send_task_success(
            taskToken=task_token,
            output=json.dumps(decision)
        )
    else:
        sf_client.send_task_failure(
            taskToken=task_token,
            error="ManagerRejected",
            cause=json.dumps(decision)
        )

    return decision


def handle_email_link(event):
    query = event.get("queryStringParameters") or {}

    action = (query.get("action") or "").lower()
    task_token = query.get("token") or ""
    provided_signature = query.get("sig") or ""
    request_id = query.get("requestId") or ""
    approval_stage = (query.get("approvalStage") or "").upper()

    if (
        action not in {"approve", "reject"}
        or not task_token
        or not provided_signature
        or not request_id
        or approval_stage not in {"MANAGER", "HR"}
    ):
        return html_response(
            400,
            "Invalid approval link",
            "The link is missing information or is not valid."
        )

    secret = get_hmac_secret()

    if not verify_signature(
        secret,
        task_token,
        action,
        provided_signature
    ):
        return html_response(
            403,
            "Access denied",
            "The approval link signature is invalid."
        )

    task_item = get_task_item(request_id, approval_stage)

    if not task_item or not task_item.get("task_token"):
        return html_response(
            410,
            "Approval link expired",
            "This approval task is no longer active."
        )

    if not hmac.compare_digest(task_item["task_token"], task_token):
        return html_response(
            403,
            "Access denied",
            "This link does not match the active approval task."
        )

    expires_at = int(task_item.get("expires_at", 0))
    if expires_at and expires_at <= int(time.time()):
        return html_response(
            410,
            "Approval link expired",
            "This approval task has expired."
        )

    send_step_functions_decision(
        task_token=task_token,
        action=action,
        approval_stage=approval_stage,
        approver_id="EMAIL_LINK",
        approver_role=approval_stage,
        comments=""
    )

    return html_response(
        200,
        "Decision recorded",
        f"The {action} decision was sent to the leave workflow."
    )


def handle_portal_decision(event):
    try:
        body = parse_json_body(event)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return json_response(400, {"message": "Request body must be valid JSON."})

    if not isinstance(body, dict):
        return json_response(400, {"message": "Request body must be a JSON object."})

    claims = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("jwt", {})
        .get("claims", {})
    )
    cognito_sub = claims.get("sub")

    if not cognito_sub:
        return json_response(401, {"message": "A valid Cognito sign-in is required."})

    approver = find_approver(cognito_sub)
    if not approver:
        return json_response(403, {
            "message": "Approver account is not uniquely linked to an employee."
        })

    approver_id = approver.get("employee_id")
    stored_role = str(approver.get("role", "")).strip().upper()

    if not approver_id:
        return json_response(403, {"message": "Approver employee record is incomplete."})

    if stored_role == "MANAGER":
        approval_stage = "MANAGER"
        approver_role = "MANAGER"
    elif stored_role in {
        "HR",
        "HR_ADMIN",
        "HR ADMIN",
        "HR ADMINISTRATOR",
        "HR MANAGER"
    }:
        approval_stage = "HR"
        approver_role = "HR"
    else:
        return json_response(403, {
            "message": "Your account is not allowed to approve leave."
        })

    path_parameters = event.get("pathParameters") or {}
    request_id = (
        path_parameters.get("request_id")
        or body.get("requestId")
        or body.get("request_id")
        or ""
    ).strip()

    action = str(body.get("action", "")).strip().lower()
    if action in {"approved", "approve"}:
        action = "approve"
    elif action in {"rejected", "reject"}:
        action = "reject"
    else:
        return json_response(400, {
            "message": "Action must be APPROVE or REJECT."
        })

    comments = body.get("comments", "")
    if not isinstance(comments, str):
        return json_response(400, {"message": "Comments must be text."})
    comments = comments.strip()[:1000]

    if not request_id:
        return json_response(400, {"message": "Request ID is required."})

    task_item = get_task_item(request_id, approval_stage)

    if not task_item or not task_item.get("task_token"):
        return json_response(409, {
            "message": "There is no active approval task for this request and stage."
        })

    expires_at = int(task_item.get("expires_at", 0))
    if expires_at and expires_at <= int(time.time()):
        return json_response(410, {"message": "This approval task has expired."})

    employee_id = task_item.get("employee_id")
    if not employee_id:
        return json_response(500, {
            "message": "The active task is missing its employee ID."
        })

    if approval_stage == "MANAGER":
        employee_result = employees_table.get_item(
            Key={"employee_id": employee_id}
        )
        employee = employee_result.get("Item")

        if not employee or employee.get("manager_id") != approver_id:
            return json_response(403, {
                "message": "This request is not assigned to your manager account."
            })

    decision = send_step_functions_decision(
        task_token=task_item["task_token"],
        action=action,
        approval_stage=approval_stage,
        approver_id=approver_id,
        approver_role=approver_role,
        comments=comments
    )

    return json_response(200, {
        "message": "Decision sent to the leave workflow.",
        "request_id": request_id,
        "status": decision["status"],
        "approval_stage": approval_stage
    })


def lambda_handler(event, context):
    method = get_http_method(event)

    try:
        if method == "GET":
            return handle_email_link(event)

        if method == "POST":
            return handle_portal_decision(event)

        if method == "OPTIONS":
            return json_response(200, {"message": "CORS preflight."})

        return json_response(405, {"message": "Method not allowed."})

    except ClientError as error:
        error_code = error.response.get("Error", {}).get("Code", "")
        print("AWS error:", error_code)

        if error_code in {
            "TaskDoesNotExist",
            "TaskTimedOut",
            "InvalidToken"
        }:
            if method == "GET":
                return html_response(
                    410,
                    "Approval task expired",
                    "This task has already been completed or has expired."
                )
            return json_response(410, {
                "message": "This task has already been completed or has expired."
            })

        if method == "GET":
            return html_response(
                500,
                "Approval error",
                "The approval could not be processed. Contact HR."
            )

        return json_response(500, {
            "message": "The approval could not be processed."
        })

    except Exception as error:
        print("Approval callback error:", type(error).__name__)

        if method == "GET":
            return html_response(
                500,
                "Approval error",
                "The approval could not be processed. Contact HR."
            )

        return json_response(500, {
            "message": "The approval could not be processed."
        })