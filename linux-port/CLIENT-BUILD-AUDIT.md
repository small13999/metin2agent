# Client build audit

Status: **not buildable in the current WSL environment**. This is a source/build audit, not a successful client build.

## Build contract observed

- `ClientVS22/client.sln` is a Visual Studio 2022 solution (`Visual Studio Version 17`) with 16 projects.
- Every project is configured for `Win32` and `PlatformToolset` `v143`.
- `UserInterface` is the application target. Its output is `binary/Metin2$(Configuration).exe`, with `SubSystem=Windows`, `LargeAddressAware=true`, and `UACExecutionLevel=RequireAdministrator`.
- The other solution projects are static libraries. `Discord` emits `extern/library/Discord_d.lib` or `Discord_r.lib`; `UserInterface` consumes it through `#pragma comment`.
- The application and libraries use precompiled headers, C++ latest mode, static MSVC CRT variants, and the Win32 Windows SDK.
- `UserInterface` links Python 2.7, DevIL, Granny2, Miles, SpeedTree, DirectInput/DirectDraw/DirectShow, WinMM, IMM32, Winsock, and Crypto++ through source `#pragma comment` directives and project library search paths.
- No `PostBuildEvent`, `CustomBuild`, or packaging hook was found in the inspected `vs_files/**/*.vcxproj` files. Building the solution is therefore separate from producing a distributable client tree.

## Inputs and blockers

- The supplied external libraries are Windows COFF archives. For example, `extern/library/python27.lib` contains `pe-i386` objects and imports `python27.dll`; these are not Linux link inputs.
- `extern/include` carries Windows/DirectX/COM and Python 2.7 headers. The source directly includes `windows.h`, `d3d8.h`, `d3dx8.h`, COM browser interfaces, `winsock.h`, and other Windows-only APIs.
- The project references `extern/library/Visual_Studio` and `extern/include/Visual_Studio`, but neither directory is present in the extracted source tree. The referenced paths need to be restored or removed in a Windows build checkout.
- `UserInterface` Release has a misspelled search-path entry, `../../exterm/library/Visual_Studio`; the following `../../extern/library` entry still exists, so this is a reproducibility defect rather than proof of a complete build.
- `cl`, `clang-cl`, and MinGW cross-compilers are not installed in this WSL environment. Podman is available, but a Linux container cannot supply the Windows SDK, MSVC ABI-compatible third-party libraries, or the client runtime.
- The archive contains source and prebuilt third-party inputs, but no verified Windows build log or Windows-capable runtime was available here. No claim of a successful rebuild is made.

## Recommended isolated build lane

Use a disposable Windows VM or a Windows CI runner; do not add Windows executables, registry state, or generated outputs to the Linux checkout.

1. Import the pinned `ClientVS22` source through the existing resolver and verify its source/archive digest before use.
2. Install Visual Studio 2022 Desktop C++ workload, MSVC v143, Windows 10 SDK, and the required DirectX-era SDK headers/libraries.
3. Restore the two `Visual_Studio` dependency directories (or make a deliberate project-file correction in the isolated build lane), then build `client.sln` as `Distribute|Win32`.
4. Preserve the exact output executable and adjacent runtime/pack tree. Record compiler version, SDK version, configuration, output SHA-256, and build log outside the Linux source tree.
5. Launch the resulting client manually against a private matching server only after the build artifact and runtime prerequisites are recorded. Capture only the bounded redacted trace lane; never copy credentials, cipher material, or raw packet payloads into this repository.

This lane is a prerequisite for a real-client trace comparison. It is not required for the source-derived protocol manifest, native headless login/movement checks, or the semantic comparator tests that can run in WSL.
