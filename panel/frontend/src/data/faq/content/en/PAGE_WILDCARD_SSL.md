# Wildcard SSL

`*.example.com` certificates for the fleet: the panel issues them, renews them and distributes them to nodes itself. You can keep several certificates for different domains, each with its own page and settings.

## How it works

1. The panel issues the certificate through Let's Encrypt, proving domain ownership with a DNS record in Cloudflare — no open ports on the servers needed.
2. The certificate goes to the nodes enabled on its page.
3. The node validates the files, keeps a copy of the current ones, writes the new ones and runs the configured reload command.
4. Once a day the panel checks the expiry date and renews ahead of time if auto-renewal is on for the certificate.

## New certificate

It starts from scratch: its own Cloudflare token, email, auto-renewal and no enabled nodes. Other certificates keep their settings.

The "Fill from …" button takes all of that from the first certificate, nodes included. You can also copy the nodes later — the server list has the same button.

## Per-node setup

Enable the node on the certificate's page, then set the folder and the command that makes the service reread its certificates — an nginx or HAProxy reload, for example. The files go into a subfolder named after the domain. If the service expects them somewhere specific, set your own file names or full paths.

Two certificates can't share the same files on a node: the panel refuses and names the domain already using them. That's why nodes with full paths are copied switched off.

## Good to know

- You need a Cloudflare API token allowed to edit the domain's DNS records. Domains from different Cloudflare accounts are fine: every certificate has its own token.
- A wildcard covers one level only: `*.example.com` fits `node1.example.com` but not `a.b.example.com`.
- The certificate directory is named after the base domain, not the subdomain — this matters when certificate paths are written into configs by hand.
- If renewal or delivery to some nodes fails, the panel sends a Telegram notification listing the problem servers.
- This differs from certificates on the HAProxy page: those are ordinary single-server certificates issued via HTTP validation.
