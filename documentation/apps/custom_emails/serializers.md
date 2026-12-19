# custom_emails serializers

The serializer layer defines the shape and validation of email-template, preview, send and log payloads. Permission checks, template rendering/sanitization, delivery task dispatch and delivery-state persistence are owned by API views and services rather than by serializers alone.

## EmailTemplateSerializer

A `ModelSerializer` for `EmailTemplate`. It exposes `id`, `name`, `subject`, `body`, `description`, `is_active`, `created_at` and `updated_at`; ID and timestamps are read-only. The template create/list/detail API uses this serializer for input validation and response representation. Detail deletion is a soft deactivation (`is_active=False`) in the view, not a serializer delete operation.

## EmailTemplatePreviewSerializer

Accepts optional `template_id`, `subject`, `body` and `user_id`. When a template ID is supplied, validation loads that template and fills omitted subject/body values from it. After validation, both subject and body must be present. The preview view builds the selected user's context, renders the subject/body and sanitizes the resulting HTML; preview does not dispatch a delivery task.

## EmailSendSerializer

Validates delivery input:

- For a test send, `is_test` requires `test_email`.
- For a normal send, at least one of `user_ids` or `emails` must be supplied.
- A supplied `template_id` must resolve to an active template.
- Without a template, both `subject` and `body` are required.

The serializer validates request shape and resolves the selected template; the API/service layer owns recipient resolution, send-log creation and Celery dispatch.

## EmailLogSerializer

A read-only `ModelSerializer` for delivery logs. It exposes the log ID, recipient relation and derived `recipient_username`, recipient email, template relation and derived `template_name`, subject, status, error message, test flag and created/sent/failed timestamps. Every declared field is read-only. Log list/detail APIs use it for output; retry behavior belongs to the API/task path.

## Sensitive fields

Recipient addresses and rendered content are operational data. Serializer fields do not contain provider/API credentials. Rendering must continue through the service's context builder and HTML sanitizer; request serializers are not a substitute for those safeguards.

## Mapping

| API operation | Serializer | Owning layer |
|---|---|---|
| Template list/create/detail/update | `EmailTemplateSerializer` | Admin API view |
| Template preview | `EmailTemplatePreviewSerializer` | Preview view + render/sanitize services |
| Send/test-send request | `EmailSendSerializer` | API view + Celery delivery tasks |
| Delivery log list/detail | `EmailLogSerializer` | Admin API view |
| Retry a failed log | No request serializer | API view + retry task |

Source of truth: `src/custom_emails/serializers.py`, `src/custom_emails/apis.py`, `src/custom_emails/urls.py`, `src/custom_emails/services.py` and `src/custom_emails/tasks.py`.
