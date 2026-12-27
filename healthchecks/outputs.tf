# Written to the Secret healthchecks-outputs (writeOutputsToSecret), which the
# VMAlertmanager mounts and reads as the webhook's url_file.
output "ping_url" {
  value = healthchecksio_check.watchdog.ping_url
}

# The check's email address (<uuid>@hc-ping.com): a mail to it is a ping.
# Copied into cluster-secrets as HEALTHCHECKS_MAIL_PING, because
# Alertmanager's email_configs cannot read the recipient from a file.
output "mail_ping_address" {
  value = "${regex("[^/]+$", healthchecksio_check.mail.ping_url)}@hc-ping.com"
}
