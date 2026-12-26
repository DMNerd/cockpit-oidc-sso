# Authelia single sign-on for Cockpit (prototype)

Log in to [Cockpit](https://cockpit-project.org/) through [Authelia](https://www.authelia.com/),
including its 2FA, without patching either one. This is an independent project, not
affiliated with Cockpit or Authelia.

This is a young project that handles logins and changes PAM. It runs on one real server so
far, so try it on a spare VM first. See [What has been tested](#what-has-been-tested).

## Recommended setup

This combination runs on a real server:

- Ubuntu 26.04 (x86-64) with Cockpit 360
- Caddy 2.11 in a rootless Podman container on the host network
- Authelia 4.39.28 in a container, requiring 2FA for the Cockpit client

Follow the setup steps below, with the changes in [Using Caddy](#using-caddy).

**Require 2FA**, as the example client does. If a user has passwordless sudo, whoever signs in
to Authelia as that user gets root. A passkey alone counts as one factor in Authelia, so
Authelia also asks for the password.

## How a login works

1. Cockpit sends the browser to `helper`, which sends it to Authelia (code flow, PKCE).
2. `helper` checks the result and returns a ticket: random, single-use, valid for 30 seconds.
3. Cockpit passes the ticket to `bearer`, which hands it to Cockpit's own session program.
4. PAM runs `pam-check`, which redeems the ticket. Cockpit then opens the Linux session.

Only `pam-check` runs as root.

## Setup

These steps use nginx. You need Python 3.9+, systemd, Cockpit, nginx, an
Authelia server with OpenID Connect enabled, HTTPS names for both, and a Linux account for each user.

1. **Keep a root shell open** until step 7 works, and back up the PAM file:

   ```bash
   sudo cp -a /etc/pam.d/cockpit /root/cockpit.pam.bak
   ```

2. Copy this folder to the machine and install the files:

   ```bash
   sudo ./install.sh
   ```

3. Add the client from `config/authelia-client.yml.example` to Authelia and restart it.
   Then set the URLs, plain-text secret and user list in `/etc/cockpit-authelia/config.ini`.
   Changes to `[users]` apply from the next login. Other changes need
   `sudo systemctl restart cockpit-authelia`.

4. Start the helper:

   ```bash
   sudo systemctl enable --now cockpit-authelia.socket cockpit-authelia.service
   ```

5. Merge `config/nginx.conf.example` into nginx, and `config/cockpit.conf.example` into
   `/etc/cockpit/cockpit.conf`. Then make Cockpit reachable only through nginx,
   because it now trusts the client address that nginx sends:

   ```bash
   sudo install -D -m 0644 config/cockpit-loopback.conf.example /etc/systemd/system/cockpit.socket.d/loopback.conf
   ```

6. Add the four lines from `config/pam-cockpit.example` to `/etc/pam.d/cockpit`, above
   its first `auth` line. Then reload nginx and restart Cockpit:

   ```bash
   sudo sh -c 'systemctl daemon-reload && systemctl reload nginx && systemctl stop cockpit && systemctl restart cockpit.socket'
   ```

7. Open your Cockpit address. You should land in Cockpit after the Authelia login.

If it fails:

```bash
sudo journalctl -b -u cockpit-authelia -u 'cockpit*' --since -10min
```

## Using Caddy

Four steps differ from the nginx setup:

- **Step 2:** name the group that Caddy runs as, for example `sudo WEB_GROUP=caddy ./install.sh`.
- **Step 4:** before starting the helper, let it listen on a local port that systemd holds:

  ```bash
  sudo install -D -m 0644 config/caddy-socket.conf.example /etc/systemd/system/cockpit-authelia.socket.d/listen.conf
  ```

  Then run `sudo systemctl daemon-reload`.
- **Step 5:** use `config/Caddyfile.example` instead of the nginx example. It talks to Cockpit
  over plain HTTP on the same machine, so add `AllowUnencrypted = true` under `[WebService]`.
- **Step 6:** restart or reload Caddy instead of nginx.

If the machine cannot look up Authelia's name itself, give only the helper its own hosts file
with `BindReadOnlyPaths=/etc/cockpit-authelia/hosts:/etc/hosts` in a drop-in for
`cockpit-authelia.service`.

## Undo

1. Remove `[OAuth]`, `[bearer]` and `ForwardedForHeader` from `cockpit.conf`.
2. Restore the PAM file, reopen Cockpit's port and restart it:

   ```bash
   sudo sh -c 'cp -a /root/cockpit.pam.bak /etc/pam.d/cockpit && rm -f /etc/systemd/system/cockpit.socket.d/loopback.conf && systemctl daemon-reload && systemctl stop cockpit && systemctl restart cockpit.socket'
   ```

## Known limits

- With `[OAuth]` set, Cockpit hides its password form. If Authelia is down, use SSH.
- Authelia shows its consent page at every login unless you change the client's `consent_mode`.
- With a private certificate authority, Python 3.13+ rejects certificates that lack an
  Authority Key Identifier. The helper then reports "Could not reach Authelia".
- Switching to admin access asks for the Linux password, unless sudo is set to `NOPASSWD`.
  Accounts without a Linux password therefore need `NOPASSWD` to use admin access.
- Logging out of Cockpit does not log you out of Authelia, or the other way round.
- SELinux (Fedora, RHEL) will probably block parts of this. No policy is included.
- Accepted tickets skip the remaining `auth` rules in the PAM file. `account` rules still
  apply, and `pam-check` itself refuses anyone in `/etc/cockpit/disallowed-users`.
- Someone allowed to log in could send another person a link holding their own fresh
  ticket, which would log that person in to the sender's account.
- The web server must run on the same machine, because the helper listens only locally.
- Cockpit's `IdleTimeout` covers only password logins, so it does not end these sessions.
- Anyone who takes over the helper can log in as any user listed in `[users]`.

## What has been tested

### On a real server

Tested on 26 December 2026 with the [recommended setup](#recommended-setup):

| Checked | Result |
|---|---|
| Login with a passkey and the Authelia password, straight into Cockpit | Works |
| Made-up ticket, or a token from elsewhere | Refused |
| Other sites behind the same Caddy and Authelia | Still answer as before |
| Offline tests on the server | Pass |

Admin access was not tested there, and `ForwardedForHeader` was not used.

### In containers

Tested on 26 December 2026 with a real browser (Chromium) in Debian 13 arm64 containers:
Cockpit 337, Authelia 4.39.28, nginx 1.26.3, systemd 257 and Python 3.13. There were no
automated tests for this part, so repeat it after larger changes.

| Area | Checked | Result |
|---|---|---|
| Login | Authelia password and TOTP, then Cockpit's terminal | Works |
| Login | With a badly formed cookie from another site | Works |
| Login | After the helper was stopped | Works, systemd starts it again |
| Login | Logging out, and logging in again after a refused login | Works |
| Login | Linux password sent directly to Cockpit | Still works |
| Refusals | Authelia user not in `[users]` | Refused |
| Refusals | User removed from `[users]`, without a restart | Refused |
| Refusals | User in `/etc/cockpit/disallowed-users` | Refused |
| Refusals | Ticket used twice, or a token from elsewhere | Refused |
| Refusals | Local user connecting to the helper's web socket | Refused |
| Admin access | Sudo user with the right Linux password | Works, commands run as root |
| Admin access | Sudo user with a wrong password | Refused, can try again |
| Admin access | Sudo user with `NOPASSWD` | Works without a password |
| Admin access | User without sudo rights | Refused |
| Admin access | Going back to limited access | Works |
| Other | Client address in Cockpit's session records | The browser's real address |
| Other | Authelia not reachable | The helper reports it instead of failing |

### Not tested

Other distributions, SELinux, and older Cockpit versions, which use a different code path in
`bearer`.

### Offline tests

The offline tests use a fake Authelia and a fake Cockpit:

```bash
python3 -m unittest discover -s tests
```
