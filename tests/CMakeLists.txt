find_package(Python3 REQUIRED COMPONENTS Interpreter)

# Before any test is declared: a host-only tree builds only these.
include(cmake/HostOnlyTests.cmake)
include(cmake/NinferTests.cmake)
include(cmake/CoreTests.cmake)
include(artifact/tests.cmake)
include(cmake/RuntimeTests.cmake)
include(cmake/ProductTests.cmake)
include(cmake/BenchSupportTests.cmake)
include(models/qwen3_5/tests.cmake)
include(models/qwen4_exp/tests.cmake)
include(models/dsv4/tests.cmake)
include(models/nemochonk/tests.cmake)
include(models/nanbeige/tests.cmake)
include(models/inkling2/tests.cmake)
include(ops/tests.cmake)

ninfer_finalize_bundle(ninfer_tests)

# A misspelt NINFER_STANDALONE_TESTS entry would otherwise be ignored without a word.
foreach(name IN LISTS NINFER_STANDALONE_TESTS)
  if(NOT TARGET ${name})
    message(FATAL_ERROR "NINFER_STANDALONE_TESTS names ${name}, which is not a test program")
  endif()
endforeach()


# Optional focused Tethys validation bundle. Reuses the original test OBJECT libraries
# and normal CMake link dependencies; the full upstream bundle and CTest registration
# are unchanged. Useful for SM70 bring-up without compiling unrelated test programs.
option(NINFER_TETHYS_VALIDATION_BUNDLE "Build the focused Tethys regression bundle" OFF)
if(NINFER_TETHYS_VALIDATION_BUNDLE AND NOT NINFER_HOST_ONLY)
  set_property(GLOBAL PROPERTY NINFER_BUNDLE_ninfer_tethys_tests_PROGRAMS
    ninfer_decode_graph_test
    ninfer_rope_test
    ninfer_qsa_test
    ninfer_qwen4_exp_memory_plan_test
    ninfer_qwen4_exp_program_plan_test
    ninfer_qwen4_exp_context_cache_test
    ninfer_qwen4_exp_endpoint_room_test
    ninfer_resource_manager_test
    ninfer_context_store_test
    ninfer_openai_schema_test
    ninfer_qwen4_exp_nvme_tier_test
    ninfer_qwen4_exp_resident_lane_test
    ninfer_qwen4_exp_expert_cache_test
    ninfer_qwen4_exp_rope_positions_test
    ninfer_qwen4_exp_ram_slots_test
    ninfer_qwen4_exp_engine_real_test
    ninfer_qwen4_exp_vision_engine_real_test
    ninfer_qwen4_exp_mtp_real_test)
  ninfer_finalize_bundle(ninfer_tethys_tests)
endif()

# After every test above exists: label each one cpu or gpu (see the file for what that means).
include(cmake/TestGpuClasses.cmake)
