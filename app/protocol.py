from urllib.parse import parse_qs, urlsplit

from app.errors import BusinessError, Missing, PayloadTooLarge
from app.jsoncodec import MAX_BODY, load, object_value


def read_body(handler):
    if handler.headers.get("Transfer-Encoding"):
        raise BusinessError("Chunked request bodies are unsupported")
    if handler.headers.get_content_type() != "application/json":
        raise BusinessError("Content-Type must be application/json")
    lengths = handler.headers.get_all("Content-Length", [])
    if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
        raise BusinessError("Provide a valid Content-Length")
    count = int(lengths[0])
    if not 0 < count <= MAX_BODY:
        raise PayloadTooLarge("JSON body must contain between 1 byte and 1 MiB")
    raw = handler.rfile.read(count)
    if len(raw) != count:
        raise BusinessError("Request body was incomplete")
    return object_value(load(raw))


def target(path):
    split = urlsplit(path)
    if split.scheme or split.netloc or split.fragment:
        raise BusinessError("Invalid request target")
    try:
        query = parse_qs(split.query, keep_blank_values=True, max_num_fields=8)
    except ValueError as error:
        raise BusinessError("Too many query parameters") from error
    if any(len(values) != 1 for values in query.values()):
        raise BusinessError("Repeated query parameter")
    return split.path, {key: values[0] for key, values in query.items()}


def query_integer(query, field, default=None, optional=False):
    raw = query.get(field)
    if raw is None and (optional or default is not None):
        return default
    if raw is None or not raw.isascii() or not raw.isdecimal() or len(raw) > 10:
        raise BusinessError(f"Invalid {field}")
    return int(raw)


def query_text(query, field, required=False, maximum=120):
    raw = query.get(field)
    if raw is None:
        if required:
            raise BusinessError(f"Invalid {field}")
        return None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > maximum:
        raise BusinessError(f"Invalid {field}")
    return raw.strip()


def callback_query_from_get(query, roster=False):
    payload = {
        "edition_id": query_text(query, "edition_id", required=True),
        "day": query_integer(query, "day"),
    }
    for field in ("market", "location", "batch"):
        value = query_text(query, field)
        if value is not None:
            payload[field] = value
    if roster:
        payload["include_roster"] = True
    return payload


def dispatch_get(service, actor, path, query):
    if path == "/v1/profile":
        return service.profile()
    if path == "/v1/callback/summary":
        return service.callback_query(actor, callback_query_from_get(query))
    if path == "/v1/callback/roster":
        return service.callback_roster(actor, callback_query_from_get(query, roster=True))
    if path == "/v1/callback/term-audit":
        return service.callback_term_audit(actor, callback_query_from_get(query))
    if path == "/v1/callback/appointments":
        return service.callback_appointments(
            actor, query_text(query, "edition_id", required=True),
            query_integer(query, "day", optional=True))
    if path == "/v1/releases":
        return service.info(actor)
    if path == "/v1/deltas":
        return service.deltas(actor, query_integer(query, "after", 0),
                              query_integer(query, "ceiling", optional=True), query_integer(query, "limit", 25))
    if path == "/v1/audit":
        return {"events": service.events(actor, query_integer(query, "after", 0))}
    if path == "/v1/measurements":
        return service.measurements(actor, query_integer(query, "generation"))
    raise Missing("No such endpoint")


def dispatch_post(service, actor, path, payload, key):
    if path == "/v1/search":
        return service.search(actor, payload.get("query"), payload.get("observe", False))
    if path == "/v1/preview":
        return service.preview(actor, payload)
    if path == "/v1/feedback":
        return service.add_feedback(actor, payload)
    if path == "/v1/callback/query":
        return service.callback_query(actor, payload)
    if path == "/v1/callback/roster":
        return service.callback_roster(actor, payload)
    if path == "/v1/callback/term-audit":
        return service.callback_term_audit(actor, payload)
    if path == "/v1/callback/cards":
        return service.callback_import_cards(actor, payload)
    if path == "/v1/callback/clicks":
        return service.callback_record_click(actor, payload, key)
    if path == "/v1/callback/appointments":
        return service.callback_schedule(actor, payload, key)
    commands = {"ingest", "stage", "publish", "rollback", "operate"}
    prefix = "/v1/"
    if path.startswith(prefix) and path[len(prefix):] in commands:
        return service.edit(actor, path[len(prefix):], payload, key)
    raise Missing("No such endpoint")
