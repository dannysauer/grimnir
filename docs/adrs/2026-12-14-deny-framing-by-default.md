# ADR: Deny framing by default, with an allowlist for embedding

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-14 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | Which sites may show Freki's pages, the dashboard and `/docs` included, inside a frame. |
| Related | [Require a client header](2026-12-12-require-client-header.md), [#124](https://github.com/dannysauer/grimnir/pull/124) |
| Implementation | `freki/src/freki/frame_guard.py` |

## Business driver

Freki sent no framing headers, so any web page could load the dashboard or
`/docs` in a hidden frame and trick a person into clicking through it.
Clickjacking is hard to pull off against Grimnir's pages, but the fix is a
response header. The household also uses Home Assistant, which can embed a
dashboard in an iframe panel, so a blanket ban would get in the way.

## Decision

**Y statement:** We will tell browsers that no site may frame Freki unless
`FRAME_ANCESTORS` names it, because framing is the only way a hostile page
can make a person click Freki's own buttons, so embedding stays possible for
the sites the owner chooses and nothing else.

- With `FRAME_ANCESTORS` empty, every response MUST carry
  `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'`.
- With an allowlist, responses MUST carry the CSP header with that list, and
  no `X-Frame-Options`, which can't express an allowlist and would override
  it in older browsers.
- Freki MUST refuse wildcards, bare schemes, and any value that could break
  the header, and MUST stop at startup when the value is invalid.

## Consequences

- Embedding the dashboard in Home Assistant needs `FRAME_ANCESTORS` set to
  Home Assistant's origin.
- In allowlist mode, browsers that only understand `X-Frame-Options` get no
  protection. Every current browser understands `frame-ancestors`.
- Unhandled-exception 500s are produced outside all middleware and carry no
  framing headers. Their body is plain text, so there's nothing to click.

## Alternatives considered

### Keep the current approach

No headers. Any site can frame the dashboard and `/docs`.

### Always deny framing

Simpler, and stricter. It blocks a Home Assistant iframe panel with no way
to allow it short of a code change.

## Corrections

- 2026-12-31: an unhandled-exception 500 now has a JSON body, not plain text.
  A browser doesn't render it as a page, so the decision is unchanged.
