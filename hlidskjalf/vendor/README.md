# Vendored scripts

Freki serves these files with the dashboard, so Hlidskjalf starts and labeling
works when the network can't reach a CDN
([#114](https://github.com/dannysauer/grimnir/issues/114)).

| File | Package | License |
| --- | --- | --- |
| `chart.umd.min.js` | [`chart.js`](https://www.npmjs.com/package/chart.js) 4.6.3, `dist/chart.umd.min.js` | MIT, in `chart.js-LICENSE.md` |
| `chartjs-adapter-date-fns.bundle.min.js` | [`chartjs-adapter-date-fns`](https://www.npmjs.com/package/chartjs-adapter-date-fns) 3.0.0, `dist/chartjs-adapter-date-fns.bundle.min.js` | MIT, in `chartjs-adapter-date-fns-LICENSE.md`. The bundle includes `date-fns`, built against 2.19, which is MIT, in `date-fns-LICENSE.md` |

The files are copied unchanged from the npm packages. Chart.js's source map
isn't vendored, so browser devtools report a 404 for `chart.umd.min.js.map`.

Renovate doesn't track these files, and security advisories for the packages
don't reach the repository, so update them by hand. From the repository root,
set the versions you're updating to:

```bash
CHARTJS=4.6.3
ADAPTER=3.0.0
tmp=$(mktemp -d)
(cd "$tmp" && npm pack "chart.js@$CHARTJS" "chartjs-adapter-date-fns@$ADAPTER" \
  && mkdir chartjs adapter \
  && tar xzf "chart.js-$CHARTJS.tgz" -C chartjs \
  && tar xzf "chartjs-adapter-date-fns-$ADAPTER.tgz" -C adapter)
cp "$tmp/chartjs/package/dist/chart.umd.min.js" hlidskjalf/vendor/
cp "$tmp/chartjs/package/LICENSE.md" hlidskjalf/vendor/chart.js-LICENSE.md
cp "$tmp/adapter/package/dist/chartjs-adapter-date-fns.bundle.min.js" hlidskjalf/vendor/
cp "$tmp/adapter/package/LICENSE.md" hlidskjalf/vendor/chartjs-adapter-date-fns-LICENSE.md
rm -rf "$tmp"
```

If a new adapter release bundles a different `date-fns` major version, replace
`date-fns-LICENSE.md` with that version's license. Update the versions in the
table above, and in `docs/monorepo.md` if the Chart.js major version changes.
Then open the Chart tab and confirm both charts draw, with times on the x-axis.
That axis comes from the adapter.
