# Vendor overrides

One small YAML file per vendor that differs from its template, named after the
vendor (for example `V0412.yaml`). Most vendors have no file here.

Keys (all optional):

```yaml
columns:        # canonical field -> this vendor's source column
  agent_npn: Producer NPN
conversions:    # canonical field -> conversion; null removes the template's conversion
  effective_date: {date_format: "%m/%d/%Y"}
constants:      # canonical field -> fixed value when the file does not carry it
  carrier_id: CAR03
reader:         # reader settings, for example a different delimiter or header row
  delimiter: "|"
```

These are merged on top of the vendor's template and the `overrides` column in
`vendors/registry.csv`. Changes here go through a pull request like code.
