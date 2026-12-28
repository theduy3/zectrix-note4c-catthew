#include "hearth_ota.h"
#include <cstdio>
#include <cstring>
#include <string>
#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "psa/crypto.h"

#ifndef HEARTH_COMMIT
#define HEARTH_COMMIT "unknown"
#endif

namespace {
constexpr const char* kTag = "hearth_ota";
// The home Dell server mirrors the pinned GitHub release into
// ~/note4c-ota/www every ten minutes and serves it over LAN HTTPS with a
// real Let's Encrypt certificate, so updates do not depend on the internet
// path to GitHub once the mirror is fresh.
constexpr const char* kManifestUrl =
    "https://note4c.theduy.cloud:8449/manifest.json";
constexpr const char* kBinaryUrl =
    "https://note4c.theduy.cloud:8449/hearth.bin";
constexpr size_t kBufferSize = 4096;
constexpr int64_t kMaxImageBytes = 0x3c0000;  // matches the OTA slot size in partitions.csv

struct Buffer {
    uint8_t data[kBufferSize];
};

bool HexValid(const char* text, size_t length) {
    if (strlen(text) != length) return false;
    for (size_t i = 0; i < length; ++i) {
        char ch = text[i];
        if (!((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f'))) return false;
    }
    return true;
}

// Open a GET request and follow redirects explicitly. The release binary is
// served by a different host than github.com, and redirect handling in the
// chunked esp_http_client flow has varied across IDF versions, so the
// Location header is followed by hand with the certificate bundle validated
// on every hop. Returns an open client whose status the caller inspects, or
// nullptr when no connection could be made at all.
esp_http_client_handle_t OpenFollowed(std::string url) {
    for (int hop = 0; hop < 5; ++hop) {
        esp_http_client_config_t config = {};
        config.url = url.c_str();
        config.crt_bundle_attach = esp_crt_bundle_attach;
        config.timeout_ms = 20000;
        config.buffer_size = kBufferSize;
        config.buffer_size_tx = 1024;
        config.disable_auto_redirect = true;
        esp_http_client_handle_t client = esp_http_client_init(&config);
        if (!client) return nullptr;
        if (esp_http_client_open(client, 0) != ESP_OK) {
            esp_http_client_cleanup(client);
            return nullptr;
        }
        esp_http_client_fetch_headers(client);
        int status = esp_http_client_get_status_code(client);
        bool redirect = status == 301 || status == 302 || status == 303 || status == 307 || status == 308;
        if (!redirect) return client;
        char* header = nullptr;
        if (esp_http_client_get_header(client, "Location", &header) != ESP_OK || !header || !header[0]) {
            esp_http_client_close(client);
            esp_http_client_cleanup(client);
            return nullptr;
        }
        std::string location = header;
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        if (location.compare(0, 8, "https://") != 0) return nullptr;
        url = location;
    }
    return nullptr;
}

// GET a small JSON document. Returns nullptr on failure.
cJSON* FetchJson(const char* url) {
    esp_http_client_handle_t client = OpenFollowed(url);
    if (!client) return nullptr;
    int64_t length = esp_http_client_get_content_length(client);
    int status = esp_http_client_get_status_code(client);
    if (status != 200 || length <= 0 || length > 4096) {
        ESP_LOGW(kTag, "manifest status %d length %lld", status, (long long)length);
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return nullptr;
    }
    char body[4097] = {};
    int64_t have = 0;
    while (have < length) {
        int n = esp_http_client_read(client, body + have, length - have);
        if (n <= 0) break;
        have += n;
    }
    esp_http_client_close(client);
    esp_http_client_cleanup(client);
    if (have != length) return nullptr;
    return cJSON_ParseWithLength(body, static_cast<size_t>(length));
}

std::string JsonString(cJSON* object, const char* key) {
    cJSON* value = cJSON_GetObjectItemCaseSensitive(object, key);
    return cJSON_IsString(value) && value->valuestring ? value->valuestring : "";
}
}  // namespace

void HearthOtaMarkValid() {
    esp_ota_img_states_t state = ESP_OTA_IMG_VALID;
    const esp_partition_t* running = esp_ota_get_running_partition();
    if (running && esp_ota_get_state_partition(running, &state) == ESP_OK && state != ESP_OTA_IMG_VALID) {
        if (esp_ota_mark_app_valid_cancel_rollback() == ESP_OK) {
            ESP_LOGI(kTag, "running image marked valid");
        }
    }
}

HearthOtaResult HearthOtaUpdateFromRelease() {
    cJSON* manifest = FetchJson(kManifestUrl);
    if (!manifest) {
        ESP_LOGW(kTag, "no manifest");
        return HearthOtaResult::kFailed;
    }
    std::string commit = JsonString(manifest, "commit");
    std::string sha256 = JsonString(manifest, "sha256");
    cJSON_Delete(manifest);
    if (!HexValid(commit.c_str(), 40) || !HexValid(sha256.c_str(), 64)) {
        ESP_LOGW(kTag, "manifest fields invalid");
        return HearthOtaResult::kFailed;
    }
    if (commit == HEARTH_COMMIT) {
        ESP_LOGI(kTag, "already running %.10s", commit.c_str());
        return HearthOtaResult::kAlreadyCurrent;
    }

    const esp_partition_t* target = esp_ota_get_next_update_partition(nullptr);
    if (!target) {
        ESP_LOGW(kTag, "no OTA slot");
        return HearthOtaResult::kFailed;
    }
    esp_http_client_handle_t client = OpenFollowed(kBinaryUrl);
    if (!client) {
        ESP_LOGW(kTag, "binary connect failed");
        return HearthOtaResult::kFailed;
    }
    int64_t length = esp_http_client_get_content_length(client);
    int status = esp_http_client_get_status_code(client);
    if (status != 200 || length <= 0 || length > (int64_t)kMaxImageBytes) {
        ESP_LOGW(kTag, "binary status %d length %lld", status, (long long)length);
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return HearthOtaResult::kFailed;
    }

    esp_ota_handle_t update = 0;
    esp_err_t err = esp_ota_begin(target, OTA_WITH_SEQUENTIAL_WRITES, &update);
    if (err != ESP_OK) {
        ESP_LOGW(kTag, "ota begin failed: %s", esp_err_to_name(err));
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return HearthOtaResult::kFailed;
    }

    auto* buffer = static_cast<Buffer*>(heap_caps_malloc(sizeof(Buffer), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    if (!buffer) buffer = static_cast<Buffer*>(malloc(sizeof(Buffer)));
    if (!buffer) {
        esp_ota_abort(update);
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return HearthOtaResult::kFailed;
    }
    psa_hash_operation_t hash = psa_hash_operation_init();
    if (psa_hash_setup(&hash, PSA_ALG_SHA_256) != PSA_SUCCESS) {
        esp_ota_abort(update);
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        free(buffer);
        return HearthOtaResult::kFailed;
    }
    int64_t written = 0;
    bool failed = false;
    while (written < length && !failed) {
        int n = esp_http_client_read(client, reinterpret_cast<char*>(buffer->data), kBufferSize);
        if (n <= 0) { failed = true; break; }
        psa_hash_update(&hash, buffer->data, static_cast<size_t>(n));
        if (esp_ota_write(update, buffer->data, static_cast<size_t>(n)) != ESP_OK) { failed = true; break; }
        written += n;
        if ((written % (128 * 1024)) < kBufferSize) {
            ESP_LOGI(kTag, "downloaded %lld/%lld", (long long)written, (long long)length);
        }
    }
    uint8_t digest[32] = {};
    size_t digest_length = 0;
    psa_hash_finish(&hash, digest, sizeof(digest), &digest_length);
    free(buffer);
    esp_http_client_close(client);
    esp_http_client_cleanup(client);

    if (failed || written != length) {
        ESP_LOGW(kTag, "download incomplete %lld/%lld", (long long)written, (long long)length);
        esp_ota_abort(update);
        return HearthOtaResult::kFailed;
    }
    char hex[65] = {};
    for (int i = 0; i < 32; ++i) std::snprintf(hex + i * 2, 3, "%02x", digest[i]);
    if (sha256 != hex) {
        ESP_LOGW(kTag, "sha256 mismatch: got %s want %s", hex, sha256.c_str());
        esp_ota_abort(update);
        return HearthOtaResult::kFailed;
    }
    if (esp_ota_end(update) != ESP_OK || esp_ota_set_boot_partition(target) != ESP_OK) {
        ESP_LOGW(kTag, "ota finalize failed");
        return HearthOtaResult::kFailed;
    }
    ESP_LOGI(kTag, "update %.10s ready in %s", commit.c_str(), target->label);
    return HearthOtaResult::kUpdated;
}
