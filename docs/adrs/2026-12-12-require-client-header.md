# ADR: Require a client header on state-changing API requests

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-12 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | Which requests Freki accepts from a web browser. Excludes authentication, which stays deferred. |
| Related | [#103](https://github.com/dannysauer/grimnir/issues/103), [#124](https://github.com/dannysauer/grimnir/pull/124); [Defer authentication for the proof of concept](2026-11-27-defer-authentication.md) |
| Implementation | `freki/src/freki/client_guard.py`, `mimir/src/csi_models/client_header.py` |
| Revisit when | Freki gets authentication. Authenticated requests can drop this check, or keep the header as the client's name in audit logs. |

## Business driver

Once the model registry worked (#104), a web page open in any browser in the
house could upload a model and activate it, and Völva would run the code
inside it (#103). Removing Freki's CORS wildcard stopped such a page from
reading responses, but not from sending requests. Browsers send a
cross-origin POST without asking first when it looks like a plain form
submission, and both the model upload and the activation call qualify.

## Constraints

- Authentication is deferred for the proof of concept.
- The dashboard, Nornir, and Völva are Freki's only clients that change
  state. Home Assistant only reads.

## Decision

**Y statement:** We will reject any request under `/api/` other than GET,
HEAD, or OPTIONS that lacks an `X-Grimnir-Client` header, because a browser
asks permission before sending a cross-origin request with a custom header and
Freki never grants it, so ordinary web pages in a household browser can't
change Grimnir.

- Freki MUST return `403` for an `/api/` request other than GET, HEAD, or
  OPTIONS with no `X-Grimnir-Client` header, or a blank one.
- Every Grimnir client MUST send the header, with its own name as the value.
- Freki MUST NOT add a CORS policy that allows the `X-Grimnir-Client` header
  from other origins.

## Consequences

- Any program on the network can still send the header. This blocks web
  pages, not hosts on the LAN, and isn't authentication.
- DNS rebinding gets around it. A hostile site can point its own name at
  Freki's address; the page is then same-origin to Freki, so it can send the
  header and read responses. Freki doesn't check the `Host` header yet. A
  host allowlist closes that, and it's tracked separately because Kubernetes
  probes and Prometheus reach Freki by pod address, so a naive allowlist would
  fail them.
- The check is a middleware on the path, not the per-route scope dependency
  that the authentication record calls for. That dependency doesn't exist
  yet ([#5](https://github.com/dannysauer/grimnir/issues/5)). When it lands,
  this check either moves into it or stays as a separate layer in front of
  it; either way it's one file.
- A script or automation that changes Grimnir through the API, such as
  creating labels, has to send the header too.
- The header's value names the client, which authentication can later use in
  audit logs.

## Alternatives considered

### Keep the current approach

The CORS wildcard is gone, but a page can still send a model upload and an
activation, and model ids are sequential, so it doesn't need to read the
response.

### Check the Origin header

Browsers send `Origin` on cross-origin requests, so Freki could reject any
whose origin isn't its own. That needs no client changes, but Freki would
have to know its own public origin behind ingress and proxies, and a wrong
guess either blocks the dashboard or lets pages through.

### CSRF tokens

The dashboard would fetch a token and send it back on every change. It's the
standard fix for cookie-authenticated sites, but Freki has no sessions, so a
token adds state for no gain over a fixed header.

## Corrections

- 2026-12-15: Freki now checks the `Host` header, which closes the
  DNS-rebinding gap described under Consequences. See
  [Answer only to known host names](2026-12-15-check-host-header.md). The
  decision is unchanged.
