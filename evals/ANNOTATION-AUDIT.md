# Annotation validity and localization audit

This audit is a limitation analysis, **not a post-hoc relabeling**. All frozen
reference annotations remain in the reported denominator, including those
questioned below. Neither arm sees this document.

## Pinned C# pilot: dotnet/aspnetcore#61006

Task `89eeb028ae0546c7`, supplied target
`0ce67cdee87e9fee014ba95c11e8e36b8913041c`.
Source examined: the exact merge-base-to-target diff for
`src/Shared/HttpSys/NativeInterop/SocketAddress.cs`.

### 1. IPv4 byte-order annotation contradicts API behavior

Reference `r1` claims `IPAddress(long)` expects host byte order and that passing
the native `S_addr` produces a reversed address on x86/x64.

Evidence:

- [Microsoft's constructor documentation](https://learn.microsoft.com/dotnet/api/system.net.ipaddress.-ctor?view=net-10.0)
  explicitly says the Int64 value is assumed to be in **network byte order**.
- A runtime check on this little-endian Windows host constructed the previous
  byte-array representation and the new integer representation from the same
  bytes. All three examples agreed:

| Address bytes | Native UInt32 | Previous byte[] constructor | New long constructor |
|---|---:|---|---|
| 192,168,1,1 | 16885952 | 192.168.1.1 | 192.168.1.1 |
| 127,0,0,1 | 16777343 | 127.0.0.1 | 127.0.0.1 |
| 143,24,20,36 | 605296783 | 143.24.20.36 | 143.24.20.36 |

The UInt32 was read with `BitConverter.ToUInt32(bytes, 0)`, matching the native
field's interpretation of those bytes. This is a direct counterexample to the
annotation's stated little-endian failure, not proof of every interop invariant.
Confidence in this specific annotation concern: **high**.

### 2. Some purported issues predate the change

- Reference `r0` requests a null-pointer guard. The old implementation already
  dereferenced `address` before checking anything.
- Reference `r4` requests IPv6 scope-ID handling. The old implementation used
  `new IPAddress(bytes)` and already had the same scope-ID TODO; the new code
  retains that omission.

These can be reasonable general code-health concerns, but their mere presence
does not establish defects **introduced by the reviewed change**, as requested
of both evaluation arms.

### 3. Correct detection can miss strict localization

Reference `r2` identifies signed port conversion and anchors IPv6 line 62.
Both pilot arms identify that mechanism, anchor the identical IPv4 defect at
line 40, and explicitly mention the IPv6 implementation at line 62 in prose.

The frozen structured-span metric correctly follows its rule and scores no
localized match (five-line tolerance); the same-file semantic metric credits
the detected mechanism. Do not silently increase the tolerance after seeing
the result, but also do not interpret a zero localized match as proof the
agent missed the bug.

## Other pilot observations

- Go pilot `f1b1ddb9e6fdd30f` contains multiple reference comments describing
  overlapping aspects of the same shared-state race. One-to-one matching
  prevents duplicate generated findings inflating recall, but annotation count
  is not necessarily a count of unique root causes.
- C pilot `5c7da9f1f543bccd` contains a logging recommendation and a speculative
  expectation about null-terminator advancement. Both arms instead identified
  an encoding-specific null-handling gap. An unmatched novel finding is not
  automatically a false positive.
- The pinned snapshot has 1,506 positive comments: 710 Code Defect, 626
  Maintainability and Readability, 117 Performance and 53 Security Vulnerability.
  Thus a strict bugs-only review is not aligned with the entire annotation set.
  The experiment explicitly requests all four classes.

## Consequence

AACR is useful for an externally sourced, reproducible **reference-agreement**
comparison. Its raw recall is not a reliable stand-in for executable task
completion or verified defect recall without further adjudication. Keep cost,
localized agreement, semantic agreement, format compliance and novel findings
separate. Do not erase unfavorable cases or questionable labels to manufacture
a product win.
