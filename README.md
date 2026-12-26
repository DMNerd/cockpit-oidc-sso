# Single sign-on for Cockpit

Log in to [Cockpit](https://cockpit-project.org/) with your
[Authelia](https://www.authelia.com/) or [Authentik](https://goauthentik.io/) account, 2FA
included. Cockpit and your sign-in server stay unpatched. Other OpenID Connect providers
should work too. The project is independent and has no ties to any of them.

It is young, it handles logins, and you have to edit a PAM file to use it. So far it runs on
one real server, so try it on a spare VM first. [What has been tested](#what-has-been-tested)
has the details.

The installed files, the service and the web path are all called `cockpit-authelia` or
`authelia-sso`, whichever provider you use, because it started out supporting only Authelia.

## The setup I'd recommend

This is what the real server runs:

- Ubuntu 26.04 (x86-64) with Cockpit 360
- Caddy 2.11 in a rootless Podman container on the host network
- Authelia 4.39.28 in a container, with 2FA required for Cockpit

To copy it, follow the setup steps and swap in the changes from [Using Caddy](#using-caddy).

**Require 2FA.** If a user has passwordless sudo, anyone who can sign in as them gets root.
The example Authelia client already requires it. Authelia counts a passkey as one factor, so
it will ask for the password as well.

## How a login works

1. Cockpit sends the browser to `helper`, which passes it on to your sign-in server (code
   flow with PKCE).
2. `helper` checks the answer and hands back a ticket. It is random, works once and expires
   after 30 seconds.
3. Cockpit gives the ticket to `bearer`, which passes it to Cockpit's own session program.
4. PAM runs `pam-check` to redeem the ticket, and Cockpit opens the Linux session.

`pam-check` is the only part that runs as root.

## Setup

These steps are for nginx and Authelia. You need Python 3.9 or newer, systemd, Cockpit, nginx,
Authelia with OpenID Connect turned on, HTTPS names for Cockpit and Authelia, and a Linux
account for each user.

1. Open a root shell and keep it open until step 7 works. A mistake in the PAM file can lock
   you out of Cockpit. Back the file up:

   ```bash
   sudo cp -a /etc/pam.d/cockpit /root/cockpit.pam.bak
   ```

2. Copy this folder to the machine and install the files:

   ```bash
   sudo ./install.sh
   ```

3. Add the client from `config/authelia-client.yml.example` to Authelia and restart it. (For
   Authentik and others, see [Other providers](#other-providers).) Then fill in the addresses,
   the plain-text secret and the user list in `/etc/cockpit-authelia/config.ini`.

   Changes to `[users]` apply from the next login. After any other change, run
   `sudo systemctl restart cockpit-authelia`.

4. Start the helper:

   ```bash
   sudo systemctl enable --now cockpit-authelia.socket cockpit-authelia.service
   ```

5. Merge `config/nginx.conf.example` into nginx, and `config/cockpit.conf.example` into
   `/etc/cockpit/cockpit.conf`. Cockpit now trusts the client address that nginx sends, so
   make sure nobody can reach it except through nginx:

   ```bash
   sudo install -D -m 0644 config/cockpit-loopback.conf.example /etc/systemd/system/cockpit.socket.d/loopback.conf
   ```

6. Add the four lines from `config/pam-cockpit.example` to `/etc/pam.d/cockpit`, above its
   first `auth` line. Then reload nginx and restart Cockpit:

   ```bash
   sudo sh -c 'systemctl daemon-reload && systemctl reload nginx && systemctl stop cockpit && systemctl restart cockpit.socket'
   ```

7. Open your Cockpit address and sign in. You should land straight in Cockpit.

If you don't, the logs usually say why:

```bash
sudo journalctl -b -u cockpit-authelia -u 'cockpit*' --since -10min
```

## Using Caddy

Four of the steps change:

- In step 2, name the group Caddy runs as, for example `sudo WEB_GROUP=caddy ./install.sh`.
- Before step 4, make the helper listen on a local port. systemd holds the port, so no other
  program can take it while the helper is stopped:

  ```bash
  sudo install -D -m 0644 config/caddy-socket.conf.example /etc/systemd/system/cockpit-authelia.socket.d/listen.conf
  ```

  Then run `sudo systemctl daemon-reload`.
- In step 5, use `config/Caddyfile.example` instead of the nginx example. Caddy talks to
  Cockpit over plain HTTP on the same machine, so add `AllowUnencrypted = true` under
  `[WebService]`.
- In step 6, restart or reload Caddy instead of nginx.

The machine itself may not be able to look up your sign-in server's name. In that case, give
the helper a hosts file of its own: put
`BindReadOnlyPaths=/etc/cockpit-authelia/hosts:/etc/hosts` in a drop-in for
`cockpit-authelia.service`.

## Other providers

Any provider with OpenID Connect discovery and the authorization code flow should work.
GitHub won't, because it only offers plain OAuth 2.0.

In step 3, create the client in your provider with this redirect address:

```text
https://cockpit.example.com/authelia-sso/callback
```

Make the provider require 2FA for this client. The helper can't tell whether it was used.

### Authentik

1. Create an authorization flow for Cockpit with one authenticator validation stage in it. Set
   its "Not configured action" to "Deny", so that people without 2FA are turned away.

   Authentik then asks for 2FA twice: once when you sign in and once for Cockpit. One-time
   codes can't be reused, so you may have to wait for the next one. Set the stage's "Last
   validation threshold", for example to `hours=8`, and Authentik won't ask again for Cockpit
   during that time.
2. Create an application with the slug `cockpit` and an OAuth2/OpenID provider. Make it a
   confidential client with the "Authorization Code" grant type, and give it the redirect
   address above, a signing key and the flow from step 1.
3. Set `issuer = https://authentik.example.com/application/o/cockpit/` in `config.ini`.
4. Leave "Allow users to change username" off, which is the default. With it on, someone could
   rename themselves to a name in your `[users]` list.

### Matching users

The `[users]` list matches on the provider's username, `preferred_username`, unless you set
`username_claim` in `config.ini`. Only rely on usernames if people can't change their own.

Set it to `sub` to match on the provider's permanent ID instead. That is the safest choice, and
the one to use with Google, which doesn't send usernames. You can also use `email`, but only
addresses the provider marks as verified are accepted, and Authentik doesn't mark them by
default.

Older configuration files with an `[authelia]` section still work.

## Undo

1. Remove `[OAuth]`, `[bearer]` and `ForwardedForHeader` from `cockpit.conf`.
2. Restore the PAM file, reopen Cockpit's port and restart it:

   ```bash
   sudo sh -c 'cp -a /root/cockpit.pam.bak /etc/pam.d/cockpit && rm -f /etc/systemd/system/cockpit.socket.d/loopback.conf && systemctl daemon-reload && systemctl stop cockpit && systemctl restart cockpit.socket'
   ```

## Known limits

Logging in and out:

- Cockpit hides its password form once `[OAuth]` is set. If your sign-in server is down, use
  SSH.
- Authelia shows its consent page at every login unless you change the client's `consent_mode`.
- Logging out of Cockpit doesn't log you out of the sign-in server, or the other way round.
- Cockpit's `IdleTimeout` only covers password logins, so it won't end these sessions.
- Admin access still asks for the Linux password, unless sudo is set to `NOPASSWD`. An account
  with no Linux password needs `NOPASSWD` to use it.

Installation:

- The web server has to run on the same machine, because the helper only listens locally.
- SELinux (Fedora, RHEL) will probably block parts of this. There is no policy for it yet.
- If you run a private certificate authority, Python 3.13 and newer reject certificates without
  an Authority Key Identifier. The helper then reports "Could not reach the sign-in provider".

Security:

- Accepted tickets skip the rest of the `auth` rules in the PAM file. The `account` rules still
  apply, and `pam-check` refuses anyone in `/etc/cockpit/disallowed-users`.
- Someone who is allowed to log in could send another person a link with their own fresh ticket
  in it. That person would then be logged in to the sender's account.
- Anyone who takes over the helper can log in as any user in `[users]`.

## What has been tested

### On a real server

On 26 December 2026, with the setup recommended above:

| Checked | Result |
|---|---|
| Login with a passkey and the Authelia password, straight into Cockpit | Works |
| Made-up ticket, or a token from elsewhere | Refused |
| Other sites behind the same Caddy and Authelia | Still answer as before |
| Offline tests on the server | Pass |

I didn't test admin access there, and that server doesn't use `ForwardedForHeader`. It runs the
version from before Authentik support was added.

### Authentik in containers

On 26 December 2026, with Chromium and Debian 13 arm64 containers: Cockpit 337, Authentik
2026.11.1, nginx 1.26.3, systemd 257 and Python 3.13. Authentik was set up as described in
[Authentik](#authentik), and all its users were made up.

| Checked | Result |
|---|---|
| Password and TOTP, then Cockpit's terminal | Works |
| Logging out, and logging in again | Works |
| Matching users by `sub` | Works |
| `client_auth = client_secret_post` | Works |
| User without 2FA | Refused by Authentik |
| User not in `[users]`, or removed from it without a restart | Refused |
| User in `/etc/cockpit/disallowed-users` | Refused |
| Matching by `email` when the address isn't verified | Refused |
| Ticket used twice, or a token from elsewhere | Refused |

### Authelia in containers

On 26 December 2026, with Chromium and Debian 13 arm64 containers: Cockpit 337, Authelia
4.39.28, nginx 1.26.3, systemd 257 and Python 3.13. This was also before Authentik support was
added. None of it is automated, so repeat it after larger changes.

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

- Real logins with any provider besides Authelia and Authentik
- Other distributions
- SELinux
- Older Cockpit versions, which use a different code path in `bearer`

### Offline tests

These use a fake sign-in provider and a fake Cockpit:

```bash
python3 -m unittest discover -s tests
```
