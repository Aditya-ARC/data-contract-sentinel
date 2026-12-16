"""Multi-vendor support: templates, a vendor registry, format readers and mapping.

Every vendor is validated against the same canonical contract. What differs per
vendor (file format, column names, date formats, units, codes) is handled before
validation by the vendor's template plus a few overrides from the registry.
"""
