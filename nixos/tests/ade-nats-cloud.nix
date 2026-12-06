{ pkgs }:
pkgs.testers.runNixOSTest {
  name = "ade-nats-cloud";
  nodes.machine = { lib, pkgs, ... }: {
    imports = [ ../modules/ade-nats-cloud.nix ];
    services.tailscale.enable = true;
    systemd.services.tailscaled.serviceConfig = {
      Type = lib.mkForce "simple";
      ExecStart = lib.mkForce [ "" "${pkgs.coreutils}/bin/sleep infinity" ];
    };
    services.fail2ban.enable = true;
    services.ade-nats-cloud = {
      enable = true;
      fqdn = "cloud-nats.dclark.us";
      tailnetAddress = "100.64.0.1";
      tailnetPort = 4223;
      publicAddress = "192.0.2.10";
      publicPort = 443;
      monitorPort = 8223;
      acme.enable = false;
      tlsCertFile = "/etc/ade-nats-cloud-test/fullchain.pem";
      tlsKeyFile = "/etc/ade-nats-cloud-test/key.pem";
    };
    environment.systemPackages = [
      pkgs.natscli
      pkgs.nsc
      pkgs.openssl
      pkgs.curl
      pkgs.iproute2
      pkgs.iptables
      pkgs.jq
    ];
  };
  testScript = ''
    import json
    import shlex

    start_all()
    machine.wait_for_unit("tailscaled.service")

    # Bring up deterministic dummy tailnet + public addresses and a self-signed TLS cert.
    machine.succeed("ip link add tailscale0 type dummy && ip link set tailscale0 up && ip addr add 100.64.0.1/32 dev tailscale0")
    machine.succeed("ip link add ethpub0 type dummy && ip link set ethpub0 up && ip addr add 192.0.2.10/32 dev ethpub0")

    machine.succeed("install -d -m 0750 -o root -g ade-nats-cloud /etc/ade-nats-cloud-test")
    machine.succeed(
        "openssl req -x509 -newkey ed25519 -nodes -days 2 "
        "-subj '/CN=cloud-nats.dclark.us' "
        "-addext 'subjectAltName=DNS:cloud-nats.dclark.us,IP:192.0.2.10' "
        "-keyout /etc/ade-nats-cloud-test/key.pem "
        "-out /etc/ade-nats-cloud-test/fullchain.pem"
    )
    machine.succeed("chown root:ade-nats-cloud /etc/ade-nats-cloud-test/key.pem /etc/ade-nats-cloud-test/fullchain.pem")
    machine.succeed("chmod 0640 /etc/ade-nats-cloud-test/key.pem /etc/ade-nats-cloud-test/fullchain.pem")

    with subtest("missing public bundle fails closed"):
        machine.fail("systemctl is-active --quiet ade-nats-cloud.service")
        machine.succeed("systemctl stop ade-nats-cloud.service")

    with subtest("bundle containing a private NKey seed is refused"):
        machine.succeed("install -d -m 0700 /etc/credstore")
        poisoned = json.dumps({"operator_pub": "SA" + "A" * 56})
        machine.succeed("printf %s " + shlex.quote(poisoned) + " > /etc/credstore/ade-nats-cloud-public-bundle.json")
        machine.succeed("chmod 0400 /etc/credstore/ade-nats-cloud-public-bundle.json")
        machine.succeed("systemctl reset-failed ade-nats-cloud.service")
        machine.succeed("systemctl start ade-nats-cloud.service || true")
        machine.wait_until_fails("systemctl is-active --quiet ade-nats-cloud.service")
        machine.succeed(
            "journalctl -u ade-nats-cloud.service --no-pager | "
            "grep -F 'refusing bundle containing private key material'"
        )
        machine.succeed("systemctl stop ade-nats-cloud.service")

    with subtest("generate disposable test NATS hierarchy via nsc and start air-gapped broker"):
        machine.succeed("""
          export NSC_HOME=/tmp/nsc-test
          mkdir -p "$NSC_HOME/store" "$NSC_HOME/keys"
          export NKEYS_PATH="$NSC_HOME/keys"
          nsc --data-dir "$NSC_HOME/store" add operator --name ADE_TEST --sys
          nsc --data-dir "$NSC_HOME/store" add account --name CLOUD
          nsc --data-dir "$NSC_HOME/store" edit account --name CLOUD --js-mem-storage 64M --js-disk-storage 256M --js-streams 4 --js-consumer 32
          nsc --data-dir "$NSC_HOME/store" add account --name BRIDGE
          nsc --data-dir "$NSC_HOME/store" add user --account CLOUD --name sess_test_0001
          nsc --data-dir "$NSC_HOME/store" edit user --account CLOUD --name sess_test_0001 --conn-type WEBSOCKET
          nsc --data-dir "$NSC_HOME/store" add user --account BRIDGE --name mac_intake
          nsc --data-dir "$NSC_HOME/store" edit user --account BRIDGE --name mac_intake --conn-type STANDARD

          OP_PUB=$(nsc --data-dir "$NSC_HOME/store" describe operator --json | jq -r '.sub')
          SYS_PUB=$(nsc --data-dir "$NSC_HOME/store" describe account --name SYS --json | jq -r '.sub')
          CLOUD_PUB=$(nsc --data-dir "$NSC_HOME/store" describe account --name CLOUD --json | jq -r '.sub')
          BRIDGE_PUB=$(nsc --data-dir "$NSC_HOME/store" describe account --name BRIDGE --json | jq -r '.sub')

          OP_JWT=$(nsc --data-dir "$NSC_HOME/store" describe operator --raw | tr -d '\\n')
          SYS_JWT=$(nsc --data-dir "$NSC_HOME/store" describe account --name SYS --raw | tr -d '\\n')
          CLOUD_JWT=$(nsc --data-dir "$NSC_HOME/store" describe account --name CLOUD --raw | tr -d '\\n')
          BRIDGE_JWT=$(nsc --data-dir "$NSC_HOME/store" describe account --name BRIDGE --raw | tr -d '\\n')

          jq -n \
            --arg op_pub "$OP_PUB" --arg op_jwt "$OP_JWT" \
            --arg sys_pub "$SYS_PUB" --arg sys_jwt "$SYS_JWT" \
            --arg cloud_pub "$CLOUD_PUB" --arg cloud_jwt "$CLOUD_JWT" \
            --arg bridge_pub "$BRIDGE_PUB" --arg bridge_jwt "$BRIDGE_JWT" \
            '{
              operator_pub: $op_pub, operator_jwt: $op_jwt,
              sys_account_pub: $sys_pub, sys_account_jwt: $sys_jwt,
              cloud_account_pub: $cloud_pub, cloud_account_jwt: $cloud_jwt,
              bridge_account_pub: $bridge_pub, bridge_account_jwt: $bridge_jwt
            }' > /etc/credstore/ade-nats-cloud-public-bundle.json
          chmod 0400 /etc/credstore/ade-nats-cloud-public-bundle.json

          nsc --data-dir "$NSC_HOME/store" generate creds --account CLOUD --name sess_test_0001 > /tmp/cloud.creds
          nsc --data-dir "$NSC_HOME/store" generate creds --account BRIDGE --name mac_intake > /tmp/bridge.creds
        """)
        machine.succeed("systemctl reset-failed ade-nats-cloud.service")
        machine.succeed("systemctl start ade-nats-cloud.service")
        machine.wait_for_unit("ade-nats-cloud.service")
        machine.wait_until_succeeds("curl --fail --silent http://127.0.0.1:8223/healthz")

    with subtest("explicit non-wildcard listeners and iptables rate-limit chain"):
        l4223 = machine.succeed("ss -H -ltn 'sport = :4223'")
        assert "100.64.0.1:4223" in l4223, l4223
        assert "0.0.0.0:4223" not in l4223 and "*:4223" not in l4223

        l443 = machine.succeed("ss -H -ltn 'sport = :443'")
        assert "192.0.2.10:443" in l443, l443
        assert "0.0.0.0:443" not in l443 and "*:443" not in l443

        l8223 = machine.succeed("ss -H -ltn 'sport = :8223'")
        assert "127.0.0.1:8223" in l8223, l8223

        ipt = machine.succeed("iptables -S ade-nats-cloud-wss")
        assert "connlimit-above 16" in ipt, ipt
        assert "ade_nats_cloud_syn" in ipt, ipt
        fw = machine.succeed("iptables -S nixos-fw")
        assert "-d 192.0.2.10/32" in fw and "--dport 443" in fw and "-j ade-nats-cloud-wss" in fw, fw

    with subtest("TLS 1.3 enforced on port 443 (TLS 1.2 rejected)"):
        machine.fail("openssl s_client -connect 192.0.2.10:443 -servername cloud-nats.dclark.us -tls1_2 </dev/null")
        machine.succeed(
            "openssl s_client -connect 192.0.2.10:443 -servername cloud-nats.dclark.us "
            "-tls1_3 -CAfile /etc/ade-nats-cloud-test/fullchain.pem -verify_return_error </dev/null"
        )

    with subtest("allowed_connection_types separation: BRIDGE STANDARD-only, CLOUD WEBSOCKET-only"):
        # Use `nats pub` (which exits non-zero on Authorization Violation, unlike `nats rtt` which exits 0).
        # BRIDGE succeeds on Tailscale standard NATS (4223), fails on WSS (443).
        machine.succeed("nats --server=nats://100.64.0.1:4223 --creds=/tmp/bridge.creds pub test.bridge ok")
        machine.fail(
            "nats --server=wss://192.0.2.10:443 --tlsca=/etc/ade-nats-cloud-test/fullchain.pem "
            "--creds=/tmp/bridge.creds pub test.bridge blocked"
        )
        # CLOUD fails on Tailscale standard NATS (4223), succeeds on WSS (443).
        machine.fail("nats --server=nats://100.64.0.1:4223 --creds=/tmp/cloud.creds pub test.cloud blocked")
        machine.succeed(
            "nats --server=wss://192.0.2.10:443 --tlsca=/etc/ade-nats-cloud-test/fullchain.pem "
            "--creds=/tmp/cloud.creds pub test.cloud ok"
        )

    with subtest("zero private seeds in runtime config directory"):
        machine.fail("grep -REq 'S[OAUCNX][A-Z2-7]{56}' /run/ade-nats-cloud")
  '';
}
