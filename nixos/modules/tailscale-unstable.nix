# Tailscale unstable track (2026-12-05): the App Connectors MagicIP alpha needs the latest unstable
# client (1.105.181 or later; https://tailscale.com/docs/features/app-connectors/magicip-mode, and
# https://github.com/tailscale/tailscale/issues/22540). nixpkgs only ships stable (even minor), so this
# repackages Tailscale's static unstable tarball (pkgs.tailscale.com/unstable) and replaces pkgs.tailscale.
# To move to a newer unstable: change version and hash (sha256sum of the tarball, as SRI), nothing else.
# Revert: delete this file and its import in vps-hub/ and vps-primary/configuration.nix.
{ pkgs, ... }:
let
  version = "1.107.93";
  tailscale-unstable = pkgs.stdenvNoCC.mkDerivation {
    pname = "tailscale-unstable";
    inherit version;
    src = pkgs.fetchurl {
      url = "https://pkgs.tailscale.com/unstable/tailscale_${version}_amd64.tgz";
      hash = "sha256-rLeQ045ebrwwqNq1da/trCWWZyY2WyZ1JQYgf8YA4NY=";
    };
    dontConfigure = true;
    dontBuild = true;
    dontStrip = true;
    installPhase = ''
      runHook preInstall
      install -Dm755 tailscale  $out/bin/tailscale
      install -Dm755 tailscaled $out/bin/tailscaled
      install -Dm644 systemd/tailscaled.service $out/lib/systemd/system/tailscaled.service
      # Same edits nixpkgs makes: store paths, and the NixOS module sets PORT and FLAGS itself.
      substituteInPlace $out/lib/systemd/system/tailscaled.service \
        --replace-fail /usr/sbin/tailscaled $out/bin/tailscaled \
        --replace-fail "EnvironmentFile=/etc/default/tailscaled" ""
      runHook postInstall
    '';
    meta = {
      description = "Tailscale unstable-track static binaries";
      mainProgram = "tailscale";
      platforms = [ "x86_64-linux" ];
    };
  };
in
{
  # An overlay, not just services.tailscale.package: modules/packages.nix and the units that call
  # ${pkgs.tailscale}/bin/tailscale (briefs.nix, gradle-cache.nix) must get the same version as the daemon.
  nixpkgs.overlays = [ (final: prev: { tailscale = tailscale-unstable; }) ];
}
