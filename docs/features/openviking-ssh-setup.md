# Give this workstation SSH + root access to PC-A / PC-B

**Status: DONE (2026-11-29)** — solved without passwords: pubkey pushed to both PCs by jumping through dev PC `.161` (which already had key access). Aliases: `ssh pc-a`, `ssh pc-b`, `ssh dev-pc` (see `~/.ssh/config`).

**Goal:** `vincent@KuroLIV` (this laptop) can run `ssh wa@PC-A` and `ssh vincent@PC-B` with key auth and `sudo -n` (no password).

## 0. Status

- This workstation had **no SSH key** → one was generated:
  `~/.ssh/id_ed25519.pub`
- Both PCs are reachable but answered `Permission denied (publickey,password)` — so only the key install below is missing.

## 1. Copy the public key to PC-A (run from your OTHER dev workstation, or at PC-A)

PC-A = `wa@192.168.1.199`

```bash
ssh wa@192.168.1.199
mkdir -p ~/.ssh && chmod 700 ~/.ssh
echo 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIANtzeRy1c77F9YFllVz0OEwH90MOHW2UX5ciUtVoZkP vincent@KuroLIV-devpc' >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

## 2. Copy the public key to PC-B

PC-B = `vincent@192.168.1.170`

```bash
ssh vincent@192.168.1.170
mkdir -p ~/.ssh && chmod 700 ~/.ssh
echo 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIANtzeRy1c77F9YFllVz0OEwH90MOHW2UX5ciUtVoZkP vincent@KuroLIV-devpc' >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

## 3. Verify from THIS workstation

```bash
ssh -o BatchMode=yes wa@192.168.1.199 'hostname; sudo -n true && echo ROOT_OK'
ssh -o BatchMode=yes vincent@192.168.1.170 'hostname; sudo -n true && echo ROOT_OK'
```

Expect `ROOT_OK` on both. (Root without password comes from the existing `/etc/sudoers.d/90-agent` on each PC.)

## 4. Then send these 5 answers so the OpenViking HA setup can start

1. IPs: use LAN `192.168.1.199` / `192.168.1.170`, or Tailscale IPs?
2. Cloud provider + API-key env var (e.g. `openai` / `$OPENAI_API_KEY`) + embedding model/dimension + VLM model
3. Shared 32-char secret: should I generate one, or paste yours?
4. pip source: public PyPI OK? (it has `openviking 0.5.6`)
5. Service user: dedicated `openviking` system user (my default), or `wa`/`vincent`/root?
