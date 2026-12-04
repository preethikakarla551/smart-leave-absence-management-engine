import os
import time
import hmac
import hashlib
import html
import urllib.parse

import boto3

ses_client = boto3.client("ses")
ssm_client = boto3.client("ssm")
dynamodb = boto3.resource("dynamodb")

WORKFLOW_TASKS_TABLE = os.environ["WORKFLOW_TASKS_TABLE"]
API_GATEWAY_URL = os.environ["API_GATEWAY_URL"].rstrip("/")
SECRET_PARAM_NAME = os.environ.get(
    "SECRET_PARAM_NAME",
    "/leave_app/hmac_secret"
)
SENDER_EMAIL = os.environ["SENDER_EMAIL"]
TASK_TOKEN_TTL_SECONDS = int(
    os.environ.get("TASK_TOKEN_TTL_SECONDS", "172800")
)


def get_hmac_secret():
    result = ssm_client.get_parameter(
        Name=SECRET_PARAM_NAME,
        WithDecryption=True
    )
    return result["Parameter"]["Value"]


def make_signature(secret, task_token, action):
    message = f"{task_token}:{action}".encode("utf-8")
    return hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256
    ).hexdigest()


def make_approval_url(request_id, approval_stage, action, task_token, secret):
    signature = make_signature(secret, task_token, action)

    query = urllib.parse.urlencode({
        "action": action,
        "token": task_token,
        "sig": signature,
        "requestId": request_id,
        "approvalStage": approval_stage
    })

    return f"{API_GATEWAY_URL}/approval?{query}"


def lambda_handler(event, context):
    task_token = event["taskToken"]
    request_id = event["requestId"]
    employee_id = event["employeeId"]
    manager_email = event.get("managerEmail")

    if not manager_email:
        raise ValueError("managerEmail is missing from the Step Functions input.")

    approval_stage = event.get("approvalStage", "MANAGER").upper()
    if approval_stage not in {"MANAGER", "HR"}:
        raise ValueError("approvalStage must be MANAGER or HR.")

    leave_type = event.get("leaveType", "N/A")
    total_days = event.get("totalDays", 0)
    start_date = event.get("startDate", "")
    end_date = event.get("endDate", "")

    expires_at = int(time.time()) + TASK_TOKEN_TTL_SECONDS

    table = dynamodb.Table(WORKFLOW_TASKS_TABLE)
    table.put_item(Item={
        "request_id": request_id,
        "employee_id": employee_id,
        "approval_stage": approval_stage,
        "task_token": task_token,
        "expires_at": expires_at
    })

    secret = get_hmac_secret()

    approve_url = make_approval_url(
        request_id, approval_stage, "approve", task_token, secret
    )
    reject_url = make_approval_url(
        request_id, approval_stage, "reject", task_token, secret
    )

    safe_employee_id = html.escape(str(employee_id))
    safe_request_id = html.escape(str(request_id))
    safe_stage = html.escape(approval_stage)
    safe_leave_type = html.escape(str(leave_type))
    safe_total_days = html.escape(str(total_days))
    safe_start_date = html.escape(str(start_date))
    safe_end_date = html.escape(str(end_date))

    subject = f"Action required: leave request {request_id}"

    text_body = (
        f"Leave request for employee {employee_id}\n"
        f"Request ID: {request_id}\n"
        f"Approval stage: {approval_stage}\n"
        f"Leave type: {leave_type}\n"
        f"Duration: {total_days} day(s), {start_date} to {end_date}\n\n"
        f"Approve: {approve_url}\n"
        f"Reject: {reject_url}\n"
    )

    html_body = f"""<!doctype html>
<html>
<body style="font-family:Arial,sans-serif;background:#f4f6f8;padding:24px">
  <div style="max-width:560px;margin:auto;background:white;padding:24px;border-radius:10px">
    <h2>Leave request needs your review</h2>
    <p><b>Employee ID:</b> {safe_employee_id}</p>
    <p><b>Request ID:</b> {safe_request_id}</p>
    <p><b>Approval stage:</b> {safe_stage}</p>
    <p><b>Leave type:</b> {safe_leave_type}</p>
    <p><b>Duration:</b> {safe_total_days} day(s), {safe_start_date} to {safe_end_date}</p>
    <p style="margin-top:28px">
      <a href="{html.escape(approve_url, quote=True)}"
         style="background:#137c69;color:white;padding:12px 20px;text-decoration:none;border-radius:6px">
        Approve
      </a>
      &nbsp;
      <a href="{html.escape(reject_url, quote=True)}"
         style="background:#b42318;color:white;padding:12px 20px;text-decoration:none;border-radius:6px">
        Reject
      </a>
    </p>
    <p style="color:#666;font-size:12px;margin-top:24px">
      These links expire when the approval task expires or is completed.
    </p>
  </div>
</body>
</html>"""

    ses_client.send_email(
        Source=SENDER_EMAIL,
        Destination={"ToAddresses": [manager_email]},
        Message={
            "Subject": {"Data": subject, "Charset": "UTF-8"},
            "Body": {
                "Text": {"Data": text_body, "Charset": "UTF-8"},
                "Html": {"Data": html_body, "Charset": "UTF-8"}
            }
        }
    )

    return {
        "status": "EMAIL_SENT",
        "requestId": request_id,
        "approvalStage": approval_stage
    }