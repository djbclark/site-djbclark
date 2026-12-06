{ ... }:
{
  imports = [ ../modules/ade-nats-cloud.nix ];

  services.ade-nats-cloud = {
    # Air-gapped S9 cloud-agent NATS edge broker (completely separate from ade-nats on 4222).
    # Keep enable = false until:
    # 1. A record cloud-nats.dclark.us -> 91.90.82.78 and CNAME
    #    _acme-challenge.cloud-nats.dclark.us -> _acme-challenge-cloud-nats.<cloudflare-validation-zone> are live;
    # 2. /etc/credstore/ade-nats-cloud-public-bundle.json (public JWTs only, zero private seeds)
    #    is provisioned on vps-hub (note: bundle/revocation updates require `systemctl restart ade-nats-cloud.service`;
    #    `reload` only reloads ACME TLS certificates);
    # 3. /etc/credstore/ade-nats-cloud-acme.env (zone-scoped CF_DNS_API_TOKEN / CF_API_TOKEN) is provisioned.
    enable = false;
    fqdn = "cloud-nats.dclark.us";
    tailnetAddress = "100.82.208.87";
    tailnetPort = 4223;
    publicAddress = "91.90.82.78";
    publicPort = 443;
    monitorPort = 8223;
    publicBundleFile = "/etc/credstore/ade-nats-cloud-public-bundle.json";
    acme = {
      enable = true;
      email = "djbclark@gmail.com";
      dnsProvider = "cloudflare";
      environmentFile = "/etc/credstore/ade-nats-cloud-acme.env";
    };
  };
}
