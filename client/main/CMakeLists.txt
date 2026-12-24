set(XZ "${CMAKE_CURRENT_LIST_DIR}/../upstream/main")
set(BOARD "${XZ}/boards/waveshare/esp32-s3-audio-board")
idf_component_register(SRCS main.c discovery.c board.c network.c bridge.cc wake_prompt.c "${XZ}/audio/codecs/box_audio_codec.cc" "${XZ}/audio/audio_codec.cc" "${XZ}/settings.cc" INCLUDE_DIRS "." "${CMAKE_BINARY_DIR}" "${BOARD}" "${XZ}/audio" "${XZ}")

if(DIAG_CAPTURE)
    target_compile_definitions(${COMPONENT_LIB} PUBLIC DIAG_CAPTURE)
endif()
