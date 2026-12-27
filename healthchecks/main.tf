# The project's email integration (the account's own address by default).
data "healthchecksio_channel" "email" {
  kind = "email"
}

# Dead man's switch for the alerting pipeline: Alertmanager posts the
# always-firing Watchdog alert here every minute. When the posts stop
# (cluster, VictoriaMetrics stack or the internet uplink down) Healthchecks
# mails from the outside.
resource "healthchecksio_check" "watchdog" {
  name = "homelab-watchdog"
  desc = "Watchdog alert from the homelab Alertmanager, posted every minute"
  tags = ["homelab", "alertmanager"]

  timeout = 5 * 60
  grace   = 5 * 60
  # Alertmanager's webhook only POSTs; a GET (link preview, crawler) must
  # not count as a ping
  methods = "POST"

  channels = [data.healthchecksio_channel.email.id]
}

# End-to-end check of the alert mail path: Alertmanager also mails the
# Watchdog alert to this check's address every 30 minutes, through
# smtp-relay and iCloud. A relay that accepts mail but cannot deliver it is
# invisible to Alertmanager (the hand-off succeeds) and its alert mails
# would queue behind the same fault, so Healthchecks mails from the outside
# when these stop arriving.
resource "healthchecksio_check" "mail" {
  name = "homelab-mail"
  desc = "Watchdog alert mailed by the homelab Alertmanager through smtp-relay, every 30 minutes"
  tags = ["homelab", "alertmanager", "mail"]

  timeout = 30 * 60
  grace   = 30 * 60

  channels = [data.healthchecksio_channel.email.id]
}
