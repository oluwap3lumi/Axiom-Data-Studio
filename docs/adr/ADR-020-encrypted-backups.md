# ADR-020: Encrypted backups

- Status: accepted (2026-12-30)
- Closes threat model open item 1 for the backup archive when `AXIOM_BACKUP_ENCRYPTION=required`.

## Context

`axiom-admin backup` writes one zip holding the metadata snapshot, every referenced artifact and a signed manifest (ADR-006, ADR-014, ADR-017). It was signed but not encrypted. Anyone who obtained a copy could read every project's data, and the deployment review could only advise "encrypted media".

Backups are written by servers, which are the most exposed part of a deployment. If a server can decrypt its backups, then compromising the server exposes every old backup too.

## Decision

1. **Public-key encryption.** `axiom-admin backup-keygen FILE` creates an X25519 key pair. It writes the private key (the "identity") to `FILE` with owner-only permissions, never overwriting an existing file, and prints the public key. Backup hosts get only the public key (`AXIOM_BACKUP_RECIPIENT`). The identity is needed only to verify contents and to restore, and stays offline.
2. **An outer layer over the signed zip.** Backup, signing and restore are unchanged inside. The finished archive is encrypted in the temporary directory and only the ciphertext is published, atomically. No plaintext copy is left beside it.
3. **Format `axiom-encrypted-backup` version 1:** `MAGIC | header length | JSON header | chunks`.
   - **Header:** ephemeral X25519 public key, 32-byte salt, 7-byte nonce prefix, recipient key id, and the algorithm names, which are checked on read.
   - **Key:** `HKDF-SHA256(X25519(ephemeral, recipient), salt, info = "axiom-backup-encryption/1" + ephemeral_pub + recipient_pub)`. It is new for every file.
   - **Chunks:** AES-256-GCM over 64 KiB of plaintext. The nonce is the prefix, a 4-byte counter and a last-chunk byte. The associated data is SHA-256(magic + header).

   This is the STREAM construction, as in Tink's streaming AEAD. Reordering, dropping, truncating or appending chunks, or editing the header, fails authentication. Memory use is constant for any backup size.
4. **Modes (`AXIOM_BACKUP_ENCRYPTION`):**
   - `auto` (default) encrypts when a recipient is set;
   - `required` refuses before doing any work when it is not;
   - `off` never encrypts.
5. **Verify and restore** detect encrypted files by their magic bytes and need `--identity` (or `AXIOM_BACKUP_IDENTITY_FILE`).
   - Without it they stop with `backup_key_required`.
   - With the wrong key they stop with `backup_wrong_key`.
   - If authentication fails anywhere, they stop with `backup_corrupt` and the partial output is deleted.
   - Decryption writes a temporary plaintext copy (next to the archive for verify, inside the empty restore target for restore). The copy is removed afterwards, and checksums and the signature are then verified as before.

   Unencrypted archives keep working unchanged.

Only primitives of `cryptography`, already a dependency, are used: X25519, HKDF and AESGCM. No encryption scheme of our own design beyond the standard STREAM layout.

## Consequences

- A leaked backup, or a compromised backup host, no longer exposes data. The key-custody burden moves to the operator: **losing the identity makes every encrypted backup unrestorable.** The deployment review says to keep two offline copies.
- There is no key rotation for existing archives. Rotating means a new key pair for new backups, and keeping the old identity as long as old backups are kept.
- Verify and restore briefly hold plaintext on disk where they run. Restore produces a plaintext workspace by definition.
- Encryption hides content, not the size or timing of backups.

## Verification

- `tests/unit/test_backup_crypto.py` covers:
  - round trips at chunk boundaries (0, 1, 64 KiB − 1, 64 KiB, 64 KiB + 1, several chunks);
  - a fresh key per file;
  - a flipped bit, a dropped last chunk, a cut inside a chunk, reordered chunks and an appended chunk all being refused, with no output left behind;
  - header edits and unsupported algorithms being refused;
  - a different key being refused;
  - identity files being owner-only and never overwritten;
  - invalid keys being refused.
- `tests/integration/test_backup_restore.py` covers:
  - an encrypted backup of a populated workspace that is not a zip;
  - verify without a key, with a wrong key, with a damaged file and with the right key (the inner signature still verifies);
  - restore refused without a key and identical to the source with it;
  - `required` without a recipient writing nothing;
  - the CLI (`backup-keygen`, `backup`, `verify --identity`, and `restore` with `AXIOM_BACKUP_IDENTITY_FILE`).

  These also run on PostgreSQL + S3 in CI.

## Alternatives considered

- **age or GPG.** They add a binary or a library dependency, and with them operators manage a second tool.
- **Symmetric key on the server.** Simpler, but a compromised server could read every old backup.
- **Encrypting each zip member.** Leaks file names and sizes, and changes the archive format.
