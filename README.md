# AppleMirror

GitHub Actions builds Apple Core and GameKit for Unity from [Apple's Unity plug-ins](https://github.com/apple/unityplugins). RiseOn builds the native libraries. Apple has not signed or verified these archives.

## Install

Use Unity 6.7 or later. Merge this scope into the RiseOn registry entry in Packages/manifest.json. Keep other scopes and dependencies. Install GameKit to pull in its matching Core version.

```json
{
  "scopedRegistries": [{
    "name": "RiseOn",
    "url": "https://upm.riseongamestudio.com",
    "scopes": ["com.apple.unityplugin"]
  }],
  "dependencies": {
    "com.apple.unityplugin.gamekit": "4.1.0"
  }
}
```

The baseline is [Apple 27.0](https://github.com/apple/unityplugins/tree/ffe61740e2fad5015948b14d41dbc0486664aed0). It specifies Core 3.3.0 and GameKit 4.1.0. Check [Releases](https://github.com/riseongamestudio/AppleMirror/releases) and the [Core](https://upm.riseongamestudio.com/com.apple.unityplugin.core) and [GameKit](https://upm.riseongamestudio.com/com.apple.unityplugin.gamekit) registry entries for actual availability. Registry indexing follows publication separately.

The native targets are arm64 iOS devices, arm64 iOS Simulator and Apple silicon macOS, in Debug and Release. There are no tvOS, visionOS or Intel builds. Consumers still need to configure Game Center capabilities and sign their applications in Xcode. A successful packaging run does not test sign-in or a particular game.

## Updates

[Mirror Apple Unity plug-ins](https://github.com/riseongamestudio/AppleMirror/actions/workflows/mirror.yml) checks public stable Apple tags daily at 03:37 UTC. It resolves the source commit, reads both manifests, validates ancestry and checks published assets. A complete pair needs no Mac job. A missing package triggers GitHub-hosted Xcode 27 builds plus Linux and Windows contract tests. No local scheduler, signing key, Unity activation or personal Mac is required.

A separate read-only job checks both archives, including the dependency, license, Mach-O platform, architecture and exported symbols. Only a fresh Ubuntu job may publish. It verifies the archive hashes and main revision, creates missing assets by package version and reads them back. It never replaces existing assets. Inspect the run's diagnostic and validation receipts for the source commit, versions and binary hashes.

Manual runs default to a dry run. To publish after verification, select main and turn off dry_run. If one package is already present, rerun the workflow to resume. A conflicting version, changed license, bad native binary or unsupported upstream layout needs review.

## Source and attribution

Each package retains Apple's authorship, copyright notices and Apache License 2.0 in LICENSE.txt. RiseOn compiles the native wrappers, uses ad hoc signing for Mac bundles, materializes internal file aliases and remaps Demos sample paths to Demos~ for UPM. System frameworks remain part of the Apple SDK. See [Contributing](CONTRIBUTING.md) for validation steps.
