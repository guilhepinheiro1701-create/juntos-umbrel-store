# Derived from this Umbrel's own seed: the same on every start, different on
# every device, and never written in the package.
export APP_JUNTOS_CLIPS_AUTH_SECRET="$(derive_entropy "${app_entropy_identifier}-auth")"
export APP_JUNTOS_CLIPS_DB_PASSWORD="$(derive_entropy "${app_entropy_identifier}-db")"
