{ config, lib, pkgs, ... }:

let
  cfg = config.services.ade-nats-cloud;
  useAcme = cfg.acme.enable && cfg.tlsCertFile == null && cfg.tlsKeyFile == null;
  certFile =
    if cfg.tlsCertFile != null then
      cfg.tlsCertFile
    else
      "${config.security.acme.certs.${cfg.fqdn}.directory}/fullchain.pem";
  keyFile =
    if cfg.tlsKeyFile != null then
      cfg.tlsKeyFile
    else
      "${config.security.acme.certs.${cfg.fqdn}.directory}/key.pem";

  baseSettings = {
    server_name = "ade-cloud-${config.networking.hostName}";
    host = cfg.tailnetAddress;
    port = cfg.tailnetPort;
    http = "127.0.0.1:${toString cfg.monitorPort}";
    max_connections = cfg.maxConnections;
    max_payload = cfg.maxPayload;
    max_control_line = 4096;
    write_deadline = "10s";
    resolver = {
      type = "full";
      dir = "${cfg.dataDir}/jwt";
      allow_delete = false;
      interval = "2m";
    };
    jetstream = {
      store_dir = "${cfg.dataDir}/jetstream";
      max_mem = cfg.maxMemoryStore;
      max_file = cfg.maxFileStore;
      sync_interval = "always";
    };
    websocket = {
      host = cfg.publicAddress;
      port = cfg.publicPort;
      compression = false;
      handshake_timeout = "5s";
      tls = {
        cert_file = certFile;
        key_file = keyFile;
        min_version = "1.3";
        timeout = 5;
      };
    };
  };
  baseConfig = (pkgs.formats.json { }).generate "ade-nats-cloud-base.json" baseSettings;

  waitForTailnetAddress = pkgs.writeText "ade-nats-cloud-wait-tailnet.py" ''
    import errno
    import fcntl
    import socket
    import struct
    import sys
    import time

    request = struct.pack("16s24x", b"tailscale0")
    expected = socket.inet_aton(sys.argv[1])
    deadline = time.monotonic() + 30
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        while True:
            try:
                result = fcntl.ioctl(sock, 0x8915, request)
            except OSError as exc:
                if exc.errno not in (errno.ENODEV, errno.EADDRNOTAVAIL):
                    raise
            else:
                if result[20:24] == expected:
                    sys.exit(0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                sys.exit("ADE NATS Cloud bind address is still missing on tailscale0 after 30 seconds")
            time.sleep(min(1, remaining))
  '';

  start = pkgs.writeShellScript "ade-nats-cloud-start" ''
    set -eu
    umask 077

    bundle="$CREDENTIALS_DIRECTORY/public-bundle.json"

    # Fail closed if any private NKey seed or PEM private key appears anywhere in the public bundle.
    if ${pkgs.gnugrep}/bin/grep -Eq '(S[OAUCNX][A-Z2-7]{56}|BEGIN [A-Z ]*PRIVATE KEY)' "$bundle"; then
      echo "ade-nats-cloud: refusing bundle containing private key material" >&2
      exit 1
    fi

    # Validate exact public bundle schema (public Operator/SYS/CLOUD/BRIDGE JWTs and NKeys only).
    ${pkgs.jq}/bin/jq -e '
      type == "object" and
      (keys | sort) == [
        "bridge_account_jwt",
        "bridge_account_pub",
        "cloud_account_jwt",
        "cloud_account_pub",
        "operator_jwt",
        "operator_pub",
        "sys_account_jwt",
        "sys_account_pub"
      ] and
      (.operator_pub | type == "string" and test("^O[A-Z2-7]{55}$")) and
      (.sys_account_pub | type == "string" and test("^A[A-Z2-7]{55}$")) and
      (.cloud_account_pub | type == "string" and test("^A[A-Z2-7]{55}$")) and
      (.bridge_account_pub | type == "string" and test("^A[A-Z2-7]{55}$")) and
      (.operator_jwt | type == "string" and test("^[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+$")) and
      (.sys_account_jwt | type == "string" and test("^[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+$")) and
      (.cloud_account_jwt | type == "string" and test("^[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+$")) and
      (.bridge_account_jwt | type == "string" and test("^[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+$"))
    ' "$bundle" >/dev/null

    mkdir -p "${cfg.dataDir}/jwt" "${cfg.dataDir}/jetstream"
    ${pkgs.jq}/bin/jq -r '.operator_jwt' "$bundle" > "$RUNTIME_DIRECTORY/operator.jwt"

    ${pkgs.jq}/bin/jq --slurpfile b "$bundle" --arg opJwt "$RUNTIME_DIRECTORY/operator.jwt" '
      .operator = $opJwt |
      .system_account = $b[0].sys_account_pub |
      .resolver_preload = {
        ($b[0].sys_account_pub): $b[0].sys_account_jwt,
        ($b[0].cloud_account_pub): $b[0].cloud_account_jwt,
        ($b[0].bridge_account_pub): $b[0].bridge_account_jwt
      }
    ' ${baseConfig} > "$RUNTIME_DIRECTORY/server.json"

    exec ${pkgs.nats-server}/bin/nats-server --config "$RUNTIME_DIRECTORY/server.json"
  '';
in
{
  options.services.ade-nats-cloud = {
    enable = lib.mkEnableOption "ADE S9 air-gapped cloud-agent NATS WebSocket edge broker";

    fqdn = lib.mkOption {
      type = lib.types.str;
      default = "cloud-nats.dclark.us";
      description = "Public FQDN served by the TLS 1.3 WebSocket listener.";
    };

    tailnetAddress = lib.mkOption {
      type = lib.types.str;
      description = "Explicit Tailscale IPv4 address for the standard NATS (BRIDGE/SYS) listener.";
    };

    tailnetPort = lib.mkOption {
      type = lib.types.port;
      default = 4223;
      description = "Tailscale-only NATS port (disjoint from ade-nats 4222).";
    };

    publicAddress = lib.mkOption {
      type = lib.types.str;
      description = "Explicit non-wildcard public IPv4 address for the TLS 1.3 WebSocket listener.";
    };

    publicPort = lib.mkOption {
      type = lib.types.port;
      default = 443;
      description = "Public TLS 1.3 WebSocket port.";
    };

    monitorPort = lib.mkOption {
      type = lib.types.port;
      default = 8223;
      description = "Loopback-only HTTP monitoring port (disjoint from ade-nats 8222).";
    };

    publicBundleFile = lib.mkOption {
      type = lib.types.str;
      default = "/etc/credstore/ade-nats-cloud-public-bundle.json";
      description = "Root-owned runtime JSON file holding ONLY public Operator/SYS/CLOUD/BRIDGE JWTs and NKeys (never private seeds; outside /nix/store).";
    };

    tlsCertFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional explicit TLS fullchain PEM path (used by offline VM tests; null uses security.acme).";
    };

    tlsKeyFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional explicit TLS private key PEM path (used by offline VM tests; null uses security.acme).";
    };

    acme = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Provision TLS certificate for fqdn via security.acme DNS-01.";
      };
      email = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "ACME registration email.";
      };
      dnsProvider = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "lego DNS-01 provider name (e.g. dyn, cloudflare, spaceship).";
      };
      environmentFile = lib.mkOption {
        type = lib.types.str;
        default = "/etc/credstore/ade-nats-cloud-acme.env";
        description = "Root-owned runtime env file with DNS-01 API credentials (outside /nix/store).";
      };
    };

    dataDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/ade-nats-cloud";
    };

    maxMemoryStore = lib.mkOption {
      type = lib.types.ints.positive;
      default = 134217728; # 128 MiB
    };

    maxFileStore = lib.mkOption {
      type = lib.types.ints.positive;
      default = 536870912; # 512 MiB (matches docs/s9-cloud-paseo.md §B.2)
    };

    maxConnections = lib.mkOption {
      type = lib.types.ints.positive;
      default = 256;
    };

    maxPayload = lib.mkOption {
      type = lib.types.ints.positive;
      default = 1048576; # 1 MiB (CLOUD user JWTs enforce 256 KiB; BRIDGE allows up to 1 MiB)
    };

    connLimitPerIp = lib.mkOption {
      type = lib.types.ints.positive;
      default = 16;
    };

    synRateLimit = lib.mkOption {
      type = lib.types.str;
      default = "30/min";
    };

    synRateBurst = lib.mkOption {
      type = lib.types.ints.positive;
      default = 60;
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = config.services.tailscale.enable;
        message = "ade-nats-cloud requires Tailscale for its BRIDGE/SYS listener.";
      }
      {
        assertion = config.networking.firewall.enable;
        message = "ade-nats-cloud requires the host firewall.";
      }
      {
        assertion =
          builtins.match "100\\.(6[4-9]|[7-9][0-9]|1[0-1][0-9]|12[0-7])\\.[0-9]+\\.[0-9]+" cfg.tailnetAddress != null;
        message = "ade-nats-cloud tailnetAddress must be an explicit Tailscale IPv4 address in 100.64.0.0/10.";
      }
      {
        assertion =
          builtins.match "[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+" cfg.publicAddress != null
          && cfg.publicAddress != "0.0.0.0"
          && !(lib.hasPrefix "127." cfg.publicAddress)
          && builtins.match "100\\.(6[4-9]|[7-9][0-9]|1[0-1][0-9]|12[0-7])\\.[0-9]+\\.[0-9]+" cfg.publicAddress == null;
        message = "ade-nats-cloud publicAddress must be an explicit non-wildcard, non-loopback, non-tailnet IPv4 address.";
      }
      {
        assertion = lib.hasPrefix "/" cfg.publicBundleFile && !(lib.hasPrefix "/nix/store/" cfg.publicBundleFile);
        message = "ade-nats-cloud publicBundleFile must be an absolute runtime path outside /nix/store.";
      }
      {
        assertion = (cfg.tlsCertFile == null) == (cfg.tlsKeyFile == null);
        message = "ade-nats-cloud tlsCertFile and tlsKeyFile must either both be set or both be null.";
      }
      {
        assertion =
          !useAcme
          || (
            cfg.acme.dnsProvider != null
            && cfg.acme.email != null
            && lib.hasPrefix "/" cfg.acme.environmentFile
            && !(lib.hasPrefix "/nix/store/" cfg.acme.environmentFile)
          );
        message = "ade-nats-cloud ACME DNS-01 requires acme.email, acme.dnsProvider, and a runtime acme.environmentFile outside /nix/store.";
      }
      {
        assertion = cfg.tailnetPort != 4222 && cfg.monitorPort != 8222;
        message = "ade-nats-cloud ports must remain disjoint from ade-nats (4222/8222).";
      }
    ];

    users.groups.ade-nats-cloud = { };
    users.users.ade-nats-cloud = {
      isSystemUser = true;
      group = "ade-nats-cloud";
      description = "ADE S9 air-gapped cloud-agent NATS edge broker";
    };

    security.acme = lib.mkIf useAcme {
      acceptTerms = true;
      defaults.email = cfg.acme.email;
      certs.${cfg.fqdn} = {
        dnsProvider = cfg.acme.dnsProvider;
        environmentFile = cfg.acme.environmentFile;
        group = "ade-nats-cloud";
        reloadServices = [ "ade-nats-cloud.service" ];
      };
    };

    networking.firewall = {
      interfaces.tailscale0.allowedTCPPorts = [ cfg.tailnetPort ];
      extraCommands = ''
        iptables -N ade-nats-cloud-wss 2>/dev/null || iptables -F ade-nats-cloud-wss
        iptables -A ade-nats-cloud-wss -p tcp -m connlimit --connlimit-above ${toString cfg.connLimitPerIp} --connlimit-mask 32 -j DROP
        iptables -A ade-nats-cloud-wss -p tcp --syn -m hashlimit --hashlimit-name ade_nats_cloud_syn --hashlimit-mode srcip --hashlimit-upto ${cfg.synRateLimit} --hashlimit-burst ${toString cfg.synRateBurst} -j ACCEPT
        iptables -A ade-nats-cloud-wss -p tcp --syn -j DROP
        iptables -A ade-nats-cloud-wss -j ACCEPT
        iptables -D nixos-fw -p tcp -d ${cfg.publicAddress} --dport ${toString cfg.publicPort} ! -i tailscale0 -j ade-nats-cloud-wss 2>/dev/null || true
        iptables -A nixos-fw -p tcp -d ${cfg.publicAddress} --dport ${toString cfg.publicPort} ! -i tailscale0 -j ade-nats-cloud-wss
      '';
      extraStopCommands = ''
        iptables -D nixos-fw -p tcp -d ${cfg.publicAddress} --dport ${toString cfg.publicPort} ! -i tailscale0 -j ade-nats-cloud-wss 2>/dev/null || true
        iptables -F ade-nats-cloud-wss 2>/dev/null || true
        iptables -X ade-nats-cloud-wss 2>/dev/null || true
      '';
    };

    services.fail2ban.jails = lib.mkIf config.services.fail2ban.enable {
      ade-nats-cloud = {
        enabled = true;
        settings = {
          backend = "systemd";
          journalmatch = "_SYSTEMD_UNIT=ade-nats-cloud.service";
          port = toString cfg.publicPort;
          protocol = "tcp";
          maxretry = 5;
          findtime = "10m";
          bantime = "1h";
          filter = "ade-nats-cloud";
        };
      };
    };

    environment.etc = lib.mkIf config.services.fail2ban.enable {
      "fail2ban/filter.d/ade-nats-cloud.conf".text = ''
        [Definition]
        # Match either a bare peer "<HOST>:<port>" or a forwarded-prefix
        # "<xff>/<HOST>:<port>" (always capturing the real socket peer <HOST>).
        failregex = ^.*(?: |/)<HOST>:[0-9]+ - .*authentication error.*$
                    ^.*(?: |/)<HOST>:[0-9]+ - .*Authentication Violation.*$
                    ^.*(?: |/)<HOST>:[0-9]+ - .*Authorization Violation.*$
                    ^.*TLS handshake error from <HOST>:[0-9]+.*$
                    ^.*(?: |/)<HOST>:[0-9]+ - .*websocket.*[Ee]rror.*$
        ignoreregex =
      '';
    };

    systemd.tmpfiles.rules = [
      "d ${cfg.dataDir} 0750 ade-nats-cloud ade-nats-cloud -"
    ];

    systemd.services.ade-nats-cloud = {
      description = "ADE S9 air-gapped cloud-agent NATS WebSocket edge broker";
      wantedBy = [ "multi-user.target" ];
      requires = [ "tailscaled.service" ] ++ lib.optional useAcme "acme-${cfg.fqdn}.service";
      after = [ "tailscaled.service" "network-online.target" ] ++ lib.optional useAcme "acme-${cfg.fqdn}.service";
      wants = [ "network-online.target" ];
      unitConfig = {
        RequiresMountsFor = cfg.dataDir;
        StartLimitIntervalSec = 0;
      };
      restartTriggers = [ baseConfig ];
      serviceConfig = {
        Type = "simple";
        User = "ade-nats-cloud";
        Group = "ade-nats-cloud";
        ExecStartPre = [ "${pkgs.python3}/bin/python3 ${waitForTailnetAddress} ${cfg.tailnetAddress}" ];
        ExecStart = start;
        # SIGHUP reloads TLS certificates only (for ACME reloadServices).
        # Rotating publicBundleFile (account JWTs or revocations) requires
        # `systemctl restart ade-nats-cloud.service` so start re-renders /run/ade-nats-cloud.
        ExecReload = "${pkgs.coreutils}/bin/kill -HUP $MAINPID";
        LoadCredential = [ "public-bundle.json:${cfg.publicBundleFile}" ];
        AmbientCapabilities = [ "CAP_NET_BIND_SERVICE" ];
        CapabilityBoundingSet = [ "CAP_NET_BIND_SERVICE" ];
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectControlGroups = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
        StateDirectory = "ade-nats-cloud";
        StateDirectoryMode = "0750";
        RuntimeDirectory = "ade-nats-cloud";
        RuntimeDirectoryMode = "0700";
        ReadWritePaths = [ cfg.dataDir ];
        Restart = "on-failure";
        RestartSec = "5s";
        Environment = [ "GOMEMLIMIT=96MiB" ];
        MemoryMax = "256M";
      };
    };
  };
}
