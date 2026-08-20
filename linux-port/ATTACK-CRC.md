# Attack CRC conformance

## Exact client state machine

The reference client builds an eight-byte `abCRCMagicCube` once during game loading:

- bytes `0,2,4,6` are the little-endian bytes of the process-image CRC32;
- bytes `1,3,5,7` are the little-endian bytes of the executable-file CRC32;
- the client keeps a piece index from 0 through 7;
- each `HEADER_CG_ATTACK` consumes two pieces, process first and file second;
- the emitted piece is `cube[index] XOR [102, 30, 188, 44, 39, 201, 43, 5][index]`;
- after eight pieces the index wraps to zero.

`TPacketCGAttack` is eight bytes on the wire: header, attack type, victim VID, process piece, and file piece. The client source fills the last two fields in `SendSpecial`, immediately before encryption and sequence handling.

The server reverses each pair with the same XOR values at offsets `(0,1)`, `(2,3)`, `(4,5)`, and `(6,7)`, accumulates the two CRC32 values in the descriptor, and clears the accumulated state after four attack packets. In the supplied server source, this reconstructed state is not subsequently compared or enforced; the fields and `HackCRCLog` support remain legacy/inert code. This does not make zero or arbitrary bytes protocol-equivalent to the reference client.

## Headless implementation

`docker/game/agent-client/m2_attack_crc.h` models the source algorithm and has state-transition tests in `m2_attack_crc_test.cpp`. The native client accepts either:

- `M2_ATTACK_CRC_MODE=zero` for a locale whose reference client intentionally leaves both CRC32 values at zero; or
- both `M2_ATTACK_CRC_PROC` and `M2_ATTACK_CRC_FILE`, supplied as decimal or `0x`-prefixed 32-bit values obtained from the matching reference executable/file.

With no configuration, `metin_attack` is blocked before it sends target, movement, or attack packets. `metin_attack_status` reports only `ready`/`blocked`, source category, and the next piece index; it never returns CRC values. This is deliberate: computing CRCs over the different Linux helper executable would create a deterministic but false compatibility claim.

## Remaining exactness boundary

The process CRC depends on the loaded Windows executable image, including the image bytes as mapped by `ReadProcessMemory`. The file CRC depends on the exact executable file selected by `GetExcutedFileName`. They therefore cannot be recovered from the Linux headless helper or from packet headers alone. A Windows reference run must record the two values through a private, redacted conformance channel before attack-byte equivalence can be claimed.
