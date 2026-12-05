# Rex (Superlogical's terminal multiplexer): djbclark's personal server on vps-hub (2026-12-05).
#
# The package is Superlogical's own prebuilt flake (the rex flake input in ../flake.nix, channel
# stable, pinned by flake.lock): the release binary patched for the Nix store, plus Rex's
# terminfo entry and ssh guard. Nothing here builds Rex from source.
#
# The units below are what `rex server install` writes for a personal server (checked against a
# Debian host, 2026-12-05) with the store path instead of ~/.local/bin/rex, and the same options
# as the flake's own home-manager module (which this host cannot use: no home-manager). Never run
# `rex server install` here: it would write ~/.config/systemd/user units outside this config.
#
# rex.socket is socket-activated: the first `rex` command (or an `rex -S ssh://vps-hub ...` from a
# client) starts rex.service. Rex listens only on $XDG_RUNTIME_DIR/rex/server.sock (mode 0600):
# no TCP, no Tailscale listener, no firewall change. Remote access is ssh://, through the sshd
# this host already serves.
#
# Bump: the weekly nixos-lock-update workflow runs `nix flake update`, which moves the rex input
# to the newest stable release and builds the host before promoting it (docs/nixos-in-git.md).
# By hand: `nix flake update rex` in nixos/, push, promote. A release never restarts the server
# (restartIfChanged = false): the running server keeps its version until
#   systemctl --user daemon-reload && systemctl --user restart rex.service
# which ends every Rex session.
{ lib, pkgs, rex, ... }:

let
  package = rex.packages.${pkgs.stdenv.hostPlatform.system}.rex;
in
{
  # rex and its rex-open link on the PATH of every user (ssh commands included), plus the
  # xterm-rex terminfo entry.
  environment.systemPackages = [ package ];

  # The user manager (and so rex.socket) runs from boot, not only while djbclark has a session.
  # Without it the server dies with the last login, and an ssh:// request would start it for a
  # few seconds only. Already on by hand (loginctl enable-linger); this makes it declared.
  users.users.djbclark.linger = true;

  # Rex's ssh guard: a Rex terminal's ssh sends xterm-256color to hosts that lack xterm-rex.
  # NixOS never reads /etc/ssh/ssh_config.d, so it is included from the generated ssh_config.
  programs.ssh.extraConfig = lib.mkAfter ''
    Include ${package}/share/rex/ssh_config.d/50-rex.conf
  '';

  systemd.user.sockets.rex = {
    description = "Rex Personal Server Socket";
    documentation = [ "https://superlogical.com" ];
    wantedBy = [ "sockets.target" ];
    listenStreams = [ "%t/rex/server.sock" ];
    socketConfig = {
      SocketMode = "0600";
      DirectoryMode = "0700";
      RemoveOnStop = true;
    };
  };

  systemd.user.services.rex = {
    description = "Rex Personal Server";
    documentation = [ "https://superlogical.com" ];
    # A restart ends every Rex session: a new package takes effect when djbclark restarts it.
    restartIfChanged = false;
    stopIfChanged = false;
    environment = {
      # Go refuses to start on a removed GODEBUG value that some systems set for every session.
      GODEBUG = "";
      # Where the server and its terminals find xterm-rex (empty last element: then the usual places).
      TERMINFO_DIRS = "${package}/share/terminfo:";
      # The unit sets Delegate, so each terminal may get its own cgroup (rex.service says never to set it without).
      REX_CGROUP_DELEGATED = "1";
    };
    serviceConfig = {
      # No sandboxing: Rex starts terminal programs and anything restricted here restricts them too.
      Type = "notify";
      NotifyAccess = "main";
      # No --listen and no --state-dir: the server uses the socket every `rex` command looks for.
      ExecStart = "${lib.getExe package} server run --log-format text";
      Restart = "on-failure";
      RestartSec = "5s";
      # SIGTERM to the server alone, so it saves every session before its terminals close.
      KillMode = "mixed";
      OOMPolicy = "continue";
      OOMScoreAdjust = 0;
      Delegate = true;
      DelegateSubgroup = "server";
    };
  };
}
