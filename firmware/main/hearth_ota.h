#pragma once
#include "esp_err.h"

// Result of a manual update check against the pinned firmware release.
enum class HearthOtaResult {
    kUpdated,       // new image written and selected; caller must restart
    kAlreadyCurrent,// manifest commit matches the running build
    kFailed,        // network, validation or write failure; running image untouched
};

// Downloads manifest.json and, when it names a different commit than the
// running build, streams hearth.bin into the inactive OTA slot, verifying
// the SHA-256 declared by the manifest before selecting it. The release is
// fixed at build time; redirects across hosts are followed with the CA
// certificate bundle. Blocking: a full download takes minutes on home Wi-Fi.
HearthOtaResult HearthOtaUpdateFromRelease();

// Mark the running image valid so the bootloader stops treating it as a
// rollback candidate. Called once the first frame fetch succeeds.
void HearthOtaMarkValid();
