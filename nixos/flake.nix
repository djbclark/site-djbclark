{
  description = "djbclark site NixOS hosts (vps-primary, vps-hub)";

  # The stable branch is the same stream the old `nixos` channel followed. Which commit a
  # host builds is decided by flake.lock alone; the weekly workflow
  # .github/workflows/nixos-lock-update.yml bumps it, builds the host, and promotes it
  # (docs/nixos-in-git.md).
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  # services.paseo, the Paseo agent workspace and now the only interface to the agents (2026-10-18; docs/paseo.md). Its package is
  # a tarball Forgejo CI built (forgejo.mit.edu/djbclark/paseo-nix); the host only downloads it.
  inputs.paseo-nix = {
    url = "git+https://forgejo.mit.edu/djbclark/paseo-nix";
    inputs.nixpkgs.follows = "nixpkgs";
  };
  # SIPB's Athena module (Kerberos, OpenAFS, moira/remctl/athrun); public, no credential
  # needed for the host's nightly fetch. Plan: docs/plans/vps-primary-athena.md.
  inputs.nixathena = {
    url = "git+https://forgejo.mit.edu/SIPB/nixathena.git";
    inputs.nixpkgs.follows = "nixpkgs";
  };
  # Our headless Athena + pushed-ticket OpenAFS modules (extracted 2026-10-16 from the in-tree
  # copies); its nixathena follows ours, so the host keeps building the one locked nixathena.
  inputs.athena-nixos = {
    url = "git+https://forgejo.mit.edu/djbclark/athena-nixos";
    inputs.nixpkgs.follows = "nixpkgs";
    inputs.nixathena.follows = "nixathena";
  };

  # sudo-secretspec: the privilege boundary for credentials on this host. A flake input because
  # it ships its own NixOS module (`nixosModules.default`, option services.sudo-secretspec),
  # whose sudoers policy is derived from the broker binary by import-from-derivation (Nix's
  # default allows it; vps-primary/sudo-secretspec.nix pins it). Follows our nixpkgs, same as
  # site-dann. `sudo-main` is the shipping branch (release v0.21.1-sudo.3); the weekly
  # nixos-lock-update workflow moves it and builds the result before promoting.
  inputs.sudo-secretspec = {
    url = "github:frdminc/sudo-secretspec/sudo-main";
    inputs.nixpkgs.follows = "nixpkgs";
  };

  # 2026-10-28: disko, sops-nix and hermes-agent were dropped with the `dann` output — that
  # host, its declarative disk layout, its sops secrets and its agent runtime are now their
  # own site, https://github.com/djbclark/site-dann (nixos/, deployed from its deploy-dann
  # branch). Nothing here referenced them except that one output, so this flake builds
  # exactly what it built before (proven by an identical vps-primary toplevel drv path).

  # bot-briefs: the Bot Briefs dashboard (package, overlay, services.briefs), used by vps-hub/briefs.nix (2026-11-09).
  inputs.bot-briefs = {
    url = "github:djbclark/bot-briefs";
    inputs.nixpkgs.follows = "nixpkgs";
  };

  # Rex, Superlogical's terminal multiplexer (vps-hub/rex.nix, 2026-12-05): their prebuilt flake, channel stable. The lock holds the
  # immutable release URL, so a release never changes under the lock; the weekly workflow moves it (nix flake update rex).
  inputs.rex = {
    url = "https://pkgs.superlogical.com/rex/nix/stable.tar.gz";
    inputs.nixpkgs.follows = "nixpkgs";
  };

  # disko: vps-hub's declarative disk layout, used by nixos-anywhere (2026-11-08).
  inputs.disko = {
    url = "github:nix-community/disko";
    inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs =
    {
      self,
      nixpkgs,
      athena-nixos,
      paseo-nix,
      sudo-secretspec,
      disko,
      bot-briefs,
      rex,
      ...
    }:
    {
      checks.x86_64-linux.ade-nats = import ./tests/ade-nats.nix {
        pkgs = nixpkgs.legacyPackages.x86_64-linux;
      };

      checks.x86_64-linux.ade-nats-cloud = import ./tests/ade-nats-cloud.nix {
        pkgs = nixpkgs.legacyPackages.x86_64-linux;
      };

      # services.google-proxy.homeLeg (modules/google-proxy.nix): enabled on vps-hub (2026-12-04) and off by default elsewhere
      # (vps-primary as committed; vps-hub with the enable forced off). The committed vps-hub must evaluate to the intended relay
      # (Google-only filter, no secret in the store, both credential files, firewall rule). Build-only (no VM): see
      # tests/google-home-leg.nix.
      checks.x86_64-linux.google-home-leg = import ./tests/google-home-leg.nix {
        pkgs = nixpkgs.legacyPackages.x86_64-linux;
        hubOff = self.nixosConfigurations.vps-hub.extendModules {
          modules = [ { services.google-proxy.homeLeg.enable = nixpkgs.lib.mkForce false; } ];
        };
        primaryOff = self.nixosConfigurations.vps-primary;
        hubOn = self.nixosConfigurations.vps-hub;
      };

      # The tendcf CFEngine fork, built from source (pkgs/cfengine-tendcf.nix). Built by
      # .github/workflows/nixos-cfengine-build.yml.
      packages.x86_64-linux.cfengine-tendcf =
        nixpkgs.legacyPackages.x86_64-linux.callPackage ./pkgs/cfengine-tendcf.nix { };

      # services.cfengine-tendcf: off by default, and its cf-execd unit off by default again.
      nixosModules.cfengine-tendcf = ./modules/cfengine-tendcf.nix;

      nixosConfigurations.vps-primary = nixpkgs.lib.nixosSystem {
        specialArgs = { inherit paseo-nix; };
        modules = [
          athena-nixos.nixosModules.default # nixathena default + athena + athena-afs
          paseo-nix.nixosModules.default
          sudo-secretspec.nixosModules.default # services.sudo-secretspec, enabled in vps-primary/sudo-secretspec.nix
          self.nixosModules.cfengine-tendcf # enabled by the host; cf-execd remains disabled
          ./vps-primary/configuration.nix
          # `nixos-version --configuration-revision` on the host then names the git commit.
          { system.configurationRevision = self.rev or self.dirtyRev or null; }
        ];
      };

      # vps-hub (Contabo, 2026-11-08): a clone of vps-primary minus its secrets and identity; installed
      # with nixos-anywhere. sudo-secretspec added 2026-11-09 (vps-hub/sudo-secretspec.nix).
      nixosConfigurations.vps-hub = nixpkgs.lib.nixosSystem {
        specialArgs = { inherit paseo-nix bot-briefs rex; };
        modules = [
          athena-nixos.nixosModules.default
          paseo-nix.nixosModules.default
          disko.nixosModules.disko
          sudo-secretspec.nixosModules.default # services.sudo-secretspec, enabled in vps-hub/sudo-secretspec.nix
          self.nixosModules.cfengine-tendcf
          ./vps-hub/configuration.nix
          { system.configurationRevision = self.rev or self.dirtyRev or null; }
        ];
      };
    };
}
