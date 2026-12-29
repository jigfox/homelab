# Guest Wi-Fi for parties (first used for New Year's Eve 2026): its own VLAN
# and zone with the internet plus Music Assistant (music.<domain> on the
# internal Gateway) for the party QR code, nothing else of the home network.
#
# Switch: set guest_wifi_enabled and commit; the next approved apply creates
# or removes the network, the WLAN, the zone and its policies. While it is
# off, unifi-vars may keep its keys (networks.guest, wlans.guest,
# wlan_passphrases.guest, firewall_cidrs.internal_gateway_v4) for next time.
#
# DNS is Technitium (DHCP hands it out, networks.guest.dhcp_dns), which
# resolves music.<domain> to the internal Gateway; a public resolver would
# not. Guests reach the Gateway only on 443, not the other LoadBalancers.
locals {
  guest_wifi_enabled = true
}

resource "unifi_network" "guest" {
  count = local.guest_wifi_enabled ? 1 : 0

  name        = "Guest"
  purpose     = "corporate" # like IoT: the zone policies below decide, not UniFi's guest mode
  vlan        = 5
  subnet      = local.networks.guest.subnet
  domain_name = local.networks.guest.domain_name
  auto_scale  = true
  lte_lan     = false

  dhcp_server = {
    enabled           = true
    start             = local.networks.guest.dhcp_start
    stop              = local.networks.guest.dhcp_stop
    leasetime         = "8h0m0s"
    conflict_checking = true
    dns = {
      enabled = local.networks.guest.dhcp_dns != null
      servers = local.networks.guest.dhcp_dns
    }
  }

  ipv6 = {
    interface_type = "none"
  }
}

# 5 GHz only, WPA2-PSK; guests cannot reach each other (l2_isolation). Not on
# 2.4 GHz: the APs in devices_ap_group already carry four SSIDs there (main,
# iot, eap, devices_2g), the radio's limit (api.err.TooManyWirelessNetwork).
resource "unifi_wlan" "guest" {
  count = local.guest_wifi_enabled ? 1 : 0

  name          = local.wlans.guest.ssid
  security      = "wpapsk"
  network_id    = unifi_network.guest[0].id
  user_group_id = data.unifi_client_qos_rate.default.id
  wlan_bands    = ["5g"]
  wlan_band     = "5g"
  hide_ssid     = false
  l2_isolation  = true
  pmf_mode      = "disabled"
  proxy_arp     = false
  no2ghz_oui    = true

  bss_transition             = true
  minrate_setting_preference = "auto"
  minimum_data_rate_2g_kbps  = 1000
  minimum_data_rate_5g_kbps  = 6000

  passphrase_wo         = local.wlan_passphrases.guest
  passphrase_wo_version = 1

  ap_group = {
    ids  = [data.unifi_ap_group.all.id]
    mode = "all"
  }
  wpa = {
    mode = "wpa2"
    enc  = "ccmp"
  }
  wpa3 = {
    support      = false
    transition   = false
    fast_roaming = false
    enhanced_192 = false
  }
}

resource "unifi_firewall_group" "internal_gateway_v4" {
  count = local.guest_wifi_enabled ? 1 : 0

  name    = "Internal Gateway IPv4"
  type    = "address-group"
  members = [local.firewall_cidrs.internal_gateway_v4]
}

locals {
  # merged into local.custom_zones (firewall_zones.tf)
  guest_zones = { for k, v in {
    guest = { name = "Guest", network_ids = [one(unifi_network.guest[*].id)] }
  } : k => v if local.guest_wifi_enabled }

  # merged into local.zone_policies (firewall_policies.tf); same keys and tiers.
  # Zone defaults for a custom zone: Allow All to External and Gateway, Block All
  # to Internal, Vpn and the other custom zones and from everywhere into it.
  guest_zone_policies = { for k, v in {
    # Guest -> External: Technitium and the internal Gateway's HTTPS, then no
    # other private address; the internet stays allowed by the zone default.
    "guest-external/guest-dns" = {
      name     = "Allow Guest DNS (Guest zone)"
      tier     = "ALLOW"
      protocol = "tcp_udp"
      src      = { matching_target = "ANY" }
      dst      = { matching_target = "IP", ip_group_id = unifi_firewall_group.iot_dns.id, port_matching_type = "OBJECT", port_group_id = unifi_firewall_group.dns_ports.id }
    }
    "guest-external/guest-gateway-https" = {
      name     = "Allow Guest to internal Gateway HTTPS (Guest zone)"
      tier     = "ALLOW"
      protocol = "tcp"
      src      = { matching_target = "ANY" }
      dst      = { matching_target = "IP", ip_group_id = one(unifi_firewall_group.internal_gateway_v4[*].id), port_matching_type = "OBJECT", port_group_id = unifi_firewall_group.https_ports.id }
    }
    "guest-external/guest-private" = {
      name     = "Drop Guest to private (Guest zone)"
      tier     = "BLOCK"
      protocol = "all"
      src      = { matching_target = "ANY" }
      dst      = { matching_target = "IP", ip_group_id = unifi_firewall_group.private_v4.id }
    }

    # Guest -> Gateway (the UDM itself): DHCP only.
    "guest-gateway/guest-dhcp" = {
      name     = "Allow Guest DHCP (Guest zone)"
      tier     = "ALLOW"
      protocol = "udp"
      src      = { matching_target = "ANY" }
      dst      = { matching_target = "ANY", port_matching_type = "OBJECT", port_group_id = unifi_firewall_group.dhcp_ports.id }
    }
    "guest-gateway/guest-router-drop" = {
      name     = "Drop Guest to router (Guest zone)"
      tier     = "BLOCK"
      protocol = "all"
      src      = { matching_target = "ANY" }
      dst      = { matching_target = "ANY" }
    }

    # Internal -> Guest: the replies of Technitium and the Gateway come from a
    # node on a LAN bridge, i.e. Internal -> Guest (see internal-iot/iot-replies);
    # new connections into Guest stay blocked by the zone default.
    "internal-guest/guest-replies" = {
      name       = "Allow replies into Guest (Guest zone)"
      tier       = "ALLOW"
      protocol   = "all"
      state_type = "RESPOND_ONLY"
      states     = ["ESTABLISHED", "RELATED"]
      src        = { matching_target = "ANY" }
      dst        = { matching_target = "ANY" }
    }
  } : k => v if local.guest_wifi_enabled }
}
