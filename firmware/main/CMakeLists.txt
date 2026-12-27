idf_component_register(
    SRCS "app_main.cc" "hearth_wifi.cc" "hearth_config.cc"
         "hearth_audio.cc" "hearth_net.cc" "hearth_protocol.cc" "hearth_ota.cc"
    INCLUDE_DIRS "."
    REQUIRES zectrix_epd zectrix_board nvs_flash esp_wifi esp_netif esp_event
             esp_timer esp_http_client mbedtls espressif__cjson esp_driver_gpio heap
             app_update
    EMBED_FILES "assets/setup_frame.bin" "assets/offline_badge.bin" "assets/wifi_glyph.bin"
)

execute_process(
    COMMAND git rev-parse HEAD
    WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}/..
    OUTPUT_VARIABLE HEARTH_GIT_COMMIT
    OUTPUT_STRIP_TRAILING_WHITESPACE
    ERROR_QUIET
)
if(HEARTH_GIT_COMMIT MATCHES "^[0-9a-f]{40}$")
    target_compile_definitions(${COMPONENT_LIB} PRIVATE HEARTH_COMMIT="${HEARTH_GIT_COMMIT}")
endif()
target_compile_features(${COMPONENT_LIB} PUBLIC cxx_std_17)
