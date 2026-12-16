# ADR: Answer only to known host names, and always to IP addresses

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-15 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | Which `Host` header values Freki serves, for every route. |
| Related | [Require a client header](2026-12-12-require-client-header.md), [#125](https://github.com/dannysauer/grimnir/issues/125), [#103](https://github.com/dannysauer/grimnir/issues/103) |
| Implementation | `freki/src/freki/host_guard.py`; `ALLOWED_HOSTS` in `bifrost/compose.yaml` and the Helm chart |

## Business driver

The [client header](2026-12-12-require-client-header.md) stops an ordinary web
page in a household browser from changing Grimnir. DNS rebinding gets around
it. A page loads from `attacker.example`, then the attacker repoints that name
at Freki's LAN address. The browser now treats Freki as the page's own origin,
so the page can send the header and read every response. With no model upload
secret set, that reaches code execution in Völva through
[#103](https://github.com/dannysauer/grimnir/issues/103).

The one thing the page can't change is the `Host` header, which still names
`attacker.example`. Checking it closes the hole, but a plain allowlist would
break the things that address Freki by IP: Kubernetes probes, Prometheus
scrapes, the Compose healthcheck, and anyone who opens the dashboard by IP.

## Constraints

- Probes, scrapes, Völva, Nornir, and a dashboard opened by IP address have
  to keep working on an upgrade, with nothing new configured.
- A misconfigured value has to stop Freki at startup, not serve errors.

## Decision

**Y statement:** We will serve a request only when its `Host` is an IP address,
`localhost`, or a name in `ALLOWED_HOSTS`, because rebinding needs a DNS name
the attacker controls, so IP addresses are safe to allow, and only the names a
person actually uses need listing.

- Freki MUST answer a request whose `Host` names anything else with 400,
  before any route runs.
- An IP address literal and `localhost` MUST always be allowed, with or without
  a port.
- `ALLOWED_HOSTS` is a comma-separated list of host names. An entry starting
  with `*.` matches every name under that domain, which needs at least two
  labels, so `*.io` is refused. `*` on its own turns the check off.
- Freki MUST refuse an entry with a port, a scheme, or a wildcard anywhere but
  the front, and MUST stop at startup when the value is invalid.
- Compose MUST always allow `freki`, the name Völva and Nornir use. The Helm
  chart MUST always allow the Freki Service's short name, its `.svc` name,
  and its full name under the cluster domain, and the ingress hosts. It
  leaves out `<service>.<namespace>`, because with a namespace such as `dev`
  that's a public domain anyone can buy.

## Consequences

- Anyone who opens the dashboard by a LAN name, such as `grimnir.lan`, gets
  400 until that name is in `ALLOWED_HOSTS`, or in `freki.allowedHosts` for
  Helm. Opening it by IP address keeps working.
- A rebinding page that uses an IP-literal origin isn't rebinding at all: its
  origin is already Freki's own, so allowing IP addresses gives nothing away.
- A wildcard over a domain other people can get names under, such as a
  dynamic DNS service, lets their names through. The setting's comments say
  not to do that; Freki can't tell which domains are shared.
- Setting `ALLOWED_HOSTS` under `freki.env` in Helm replaces the names the
  chart computes, so it has to repeat the Service's name for Völva and
  Nornir. `freki.allowedHosts` adds to them instead.
- This isn't authentication. Programs on the network can send any `Host`
  header they like.

## Alternatives considered

### Keep the current approach

Serve every `Host`. A rebinding page gets past the client header.

### Leave the check off until a name is configured

[#125](https://github.com/dannysauer/grimnir/issues/125) proposed this: with `ALLOWED_HOSTS` unset, serve every `Host` and
log a warning. Nobody's setup would change on an upgrade, but a default
install would stay open to rebinding, and a warning in a log nobody reads
doesn't change that. Because IP addresses stay allowed, turning the check on
breaks only dashboards opened by a LAN name, and that's a one-line fix.

### Strict allowlist, with no IP addresses allowed

Starlette's `TrustedHostMiddleware` does this. Every probe, scrape, and
healthcheck would need the right `Host` configured, and a dashboard opened by
IP would stop working.

### Check the `Origin` header instead

A rebinding page's `Origin` matches its `Host`, so comparing the two doesn't
detect it. An `Origin` allowlist would catch it, but browsers leave `Origin`
off same-origin GET requests, so reads would stay open.
