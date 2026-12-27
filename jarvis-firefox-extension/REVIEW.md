# Unlisted signing and build guide

Jarvis Companion targets **unlisted signing and self-distribution**, for normal installation that survives Firefox restarts. It is a desktop client for the user's own [Jarvis Web server](https://github.com/bigsk1/jarvis-voice). A public AMO store listing and a hosted demonstration service are not part of this distribution plan. Passing local validation is not Mozilla signing or approval.

## Submit for unlisted signing

1. At the [AMO Developer Hub](https://addons.mozilla.org/developers/), submit a new add-on and choose **On your own**. For later versions, upload a new version under the same add-on.
2. Upload `web-ext-artifacts/jarvis_companion-VERSION.zip`, not the source archive. Select desktop Firefox platforms; Android is untested. Keep the existing ID `jarvis-companion@bigsk1.com`.
3. Supply the matching `jarvis_companion-VERSION-source.zip` if requested. First-party code is readable JavaScript; the only minified runtime library is the unmodified Socket.IO release described below. Include the build instructions and submission notes from this document where the form allows them.
4. After signing completes, download the **signed `.xpi`** from the version details in the Developer Hub. Renaming the unsigned ZIP is not signing. Do not edit or repack the signed file.
5. Install it through **Firefox → Add-ons and themes → gear menu → Install Add-on From File**. Approve installation. It remains installed after restarting Firefox; `about:debugging` is only for temporary development loading.

Follow Mozilla's [self-distribution submission steps](https://extensionworkshop.com/documentation/publish/submitting-an-add-on/#self-distribution) and [file installation guide](https://extensionworkshop.com/documentation/publish/install-self-distributed/). Unlisted submissions remain subject to Mozilla's policies and possible manual review. This project supplies source and setup instructions, not a hosted review account. If Mozilla requests additional testing access, that request requires a separate decision; unlisted signing does not guarantee an exemption.

## Publish a signed update

The extension's `update_url` is **https://raw.githubusercontent.com/bigsk1/jarvis-firefox-extension/main/updates.json**. Keep this address stable. It is a JSON update manifest, not the GitHub Releases webpage. Only versions with an available signed XPI belong in its update list.

For each version, upload the unchanged Mozilla-signed XPI to a public GitHub Release with a unique version tag, such as `v0.2.2`. Then add an entry to the standalone repository's `updates.json` under `addons["jarvis-companion@bigsk1.com"].updates`:

```json
{
  "version": "VERSION",
  "update_link": "https://github.com/bigsk1/jarvis-firefox-extension/releases/download/vVERSION/SIGNED-FILENAME.xpi",
  "update_hash": "sha256:SHA256-OF-THE-SIGNED-XPI",
  "applications": {"gecko": {"strict_min_version": "140.0"}}
}
```

Replace the placeholders with the version and filename inside the signed file, its actual public download URL, and the SHA-256 of those signed bytes. The Jarvis Firefox publishing skill can prepare and validate this entry after the signed file is uploaded. Preserve older entries/assets and do not replace an existing version's bytes. The update feed is maintained only in the standalone repository, outside the source-export file set, so a later export cannot reset it.

Firefox can then discover higher signed versions through its normal update checks. Users can also choose **Check for Updates** in the Add-ons Manager. Merely uploading an XPI does not change `updates.json`, and a source-only GitHub commit must never advertise an unsigned package. See Mozilla's [update manifest format](https://extensionworkshop.com/documentation/manage/updating-your-extension/).

## Submission notes

The following describes this build for the developer form:

> Jarvis Companion is submitted for unlisted self-distribution on desktop Firefox 140+. It connects only to the Jarvis Web server configured by its user; no shared hosted service, review account, analytics, or author-operated backend is provided. Users supply their own server. Optional host access is requested for that server. Remote connections, including private LAN addresses, require HTTPS; explicitly enabled HTTP is restricted to loopback on the same computer.
>
> Chat, selected page content, and microphone audio are sent to the configured server only through the documented actions. Talk sends recorded speech after silence during an explicit session; its helper tab handles sidebar microphone acquisition. The optional Speak to interrupt setting also listens during spoken playback, stops the answer when sustained speech is detected, and sends the next turn after silence. It is off by default and adds no extension permission. Server tools, speech/model providers, and retention are configured by the server owner. PRIVACY.md describes data and permissions.
>
> First-party JavaScript is not compiled or minified. The included Socket.IO client 4.7.2 bundle, source map with readable sources, and MIT license are copied unmodified from the official npm release by scripts/vendor.mjs. package.json and package-lock.json identify the public dependency. Reproduce using npm ci, npm run vendor, npm test, and npm run build. The two known linter warnings are documented below.
>
> Firefox's built-in add-on updater separately checks a public GitHub-hosted JSON manifest and downloads signed XPI files from GitHub Releases. No Jarvis credentials or conversation content are included in those update requests.

Official dependency: [socket.io-client 4.7.2 on npm](https://www.npmjs.com/package/socket.io-client/v/4.7.2). See Mozilla's [third-party library requirements](https://extensionworkshop.com/documentation/publish/third-party-library-usage/). Do not paste personal server addresses, credentials, or private conversations into public release notes.

## Reproduce a package

Use a fresh checkout of the exact standalone commit, or unpack the matching source archive. Use npm with Node.js 22.15 or later in 22.x, or Node.js 24+. CI uses Node 22 on Ubuntu.

```sh
npm ci
npm run vendor
npm test
npm run build
```

In a Git checkout, `git diff --exit-code -- vendor/` additionally confirms that copying the pinned vendor release did not alter the committed files. An unpacked source archive does not require Git.

The output is `web-ext-artifacts/jarvis_companion-VERSION.zip`, where VERSION matches `manifest.json`, `package.json`, and the root package-lock fields. The build runs `web-ext lint --self-hosted` for the unlisted distribution channel and refuses to overwrite an existing versioned ZIP. For a rebuild of the same version, use another fresh checkout. Compare extracted file contents; ZIP container timestamps may differ.

There is no application compilation, transpilation, or custom minification. `scripts/vendor.mjs` copies the unmodified Socket.IO client 4.7.2 release bundle, matching embedded-source map, and MIT license from the locked npm package. The installer excludes tests, build dependencies/scripts, CI, the external update feed, this guide, the changelog, and the README illustration. Runtime icons, privacy information, and licenses remain included.

For matching source from this standalone checkout:

```sh
git archive --format=zip --output=/tmp/jarvis-companion-source.zip HEAD
```

Retain the source commit, source archive, installer, version, and SHA-256 checksums together outside the source tree. Do not overwrite a published version. A GitHub link is useful for review, but does not replace any source attachment requested by AMO. Follow Mozilla's [source submission guide](https://extensionworkshop.com/documentation/publish/source-code-submission/) for the chosen package.

### Dependency review boundaries

Keep `web-ext` pinned with its lockfile for reproducible linting and packaging; review compatible updates to its transitive dependencies as well. The separate Socket.IO 4.7.2 pin reproduces the official runtime bundle, source map, and license submitted for review. Updating build tools alone does not change that bundle or require a new signed extension release.

Both `npm run lint` and `npm run build` preload `scripts/domutils-compat.mjs` during linting. Running `web-ext lint` directly skips that step. The patched [domutils 4](https://github.com/fb55/domutils/releases/tag/v4.0.0) dropped the `isTag` export that `css-select` and `cheerio-select` use. A [Node module hook](https://nodejs.org/api/module.html#moduleregisterhooksoptions) restores that export from `domhandler` for those two packages. Remove the hook and direct DOM dependencies when the linter supports domutils 4 natively. Check both HTML selector tests before removing the overrides for domutils, css-what and parse5.

Review the remaining overrides and advisory matches when the toolchain changes.

- Only `multimatch` uses the minimatch 11 override. ESLint still expects the 3.x API. [GHSA-g3hv-75wg-m249](https://github.com/isaacs/minimatch/security/advisories/GHSA-g3hv-75wg-m249) describes preprocessing absent from the locked 3.1.5 implementation.
- [GHSA-gcqx-w48m-w2h4](https://github.com/TehShrike/deepmerge/issues/273) concerns attacker-controlled merge data. In this integration, `addons-linter` uses deepmerge to patch bundled Firefox schemas with fixed data; the extension files being linted are not merge inputs.
- The `ws` override updates the [Node receiver](https://github.com/websockets/ws/security/advisories/GHSA-96hv-2xvq-fx4p) under `engine.io-client`. Socket.IO's browser bundle uses Firefox's native WebSocket. Node dependencies are excluded from the installer.

These are scoped reachability assessments, not a general exemption for development dependencies. Revisit them if schema inputs, Node execution, vendoring, or packaging change.

## Functional testing with an existing Jarvis server

These steps are for an operator who already has a Jarvis Web server with Companion API 1. Features `extension.features.text`, `profile`, and `talk`, plus configured STT/chat/TTS, enable their corresponding checks. The Web origin is commonly port 5001; FastAPI on 8880 is not the extension endpoint. No additional review deployment is provisioned by this workflow.

1. Install the signed XPI using the steps above. During source development only, temporarily load `manifest.json` through `about:debugging`. Use desktop Firefox 140 or newer and a normal, non-private browser window.
2. Open the toolbar sidebar. Enter your server's HTTPS origin, connect, grant that host access, and sign in if required. Send a short chat question and reopen it through History.
3. On a public test page, click the toolbar to grant temporary tab access. Capture the page and inspect the screenshot and full-text previews. Save the reviewed text to Library, confirm its URL and capture date, and check that no chat message or screenshot was sent by that action. Capture and save again after a page change; the earlier source should remain. Then send a separate capture through chat. Unsent previews can be removed without uploading them.
4. Use **Include page**, grant optional tabs access, inspect the title/link, and send. Check the right-click selection, link, and image actions similarly. These stage content before sending.
5. For sidebar Talk, open **Settings → Microphone setup**, click **Allow microphone**, and remember Firefox's microphone decision. Keep this helper tab open. Start Talk with an empty draft, speak, and pause. Expect transcription, a chat response, spoken playback, then listening again. Start/Resume briefly selects the helper before restoring the previous tab. Capture stops during work and, by default, playback. Enable **Speak to interrupt**, speak naturally over an answer, and expect playback to stop and the next turn to follow after silence without a trigger phrase. Playback alone should not trigger an interruption. If an interruption produces no transcript, normal listening resumes without submitting a chat turn. Check Pause, Resume, End, helper closure, and reloading the saved setting without restarting capture. Repeat from the pop-out.
6. Enable optional desktop notifications in Settings, submit a short task, and switch away. Open its completion notification. Sign out and reconnect to check that saved results remain on the server.
7. With Jarvis Voice 2.55.8 or newer and a configured task worker, start an allowed background task in Jarvis Web and open the same conversation in the companion. Its card and late answer should appear without settling an unrelated active turn or triggering Talk playback. Reopen history to recover the saved result. Firefox tool calls remain foreground; task settings and cancellation stay in Jarvis Web. Web-started jobs do not trigger the extension's request-completion notifications.

The permission and data-flow explanations are in [PRIVACY.md](PRIVACY.md). Ordinary text chat does not automatically include the active tab. Talk explicitly sends speech after silence; leaving its helper tab open alone does not record. Server tools/providers and retention are controlled by that server.

## Before submitting to Mozilla

- Remote HTTP, including private LAN IPs, is rejected before connecting, including when restoring settings from an older version. The opt-in exception applies only to loopback on the same computer. Invalid TLS certificates are never bypassed.
- Review the current linter's two warnings: the official Socket.IO bundle has a `Function` fallback unused in Firefox and blocked by this extension's CSP; Firefox Android's built-in consent support begins after the desktop minimum. Android is untested. Neither warning is suppressed or proof of acceptance.
- Keep the submission notes, manifest consent categories, and privacy policy aligned with the separate server requirement, Talk's automatic speech submission, and actual data flow.
- Supply matching source/build instructions and the source-available license terms. Keep signing keys, AMO API credentials, server credentials, logs, and runtime data out of Git.

Publishing source does not sign or submit the extension. Automatic updates require a higher signed version advertised in `updates.json`; a GitHub source commit alone does not create one.
