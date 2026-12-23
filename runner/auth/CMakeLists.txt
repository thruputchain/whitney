# The auth tier harness: runs hogd's AuthServer against a mock DB with the
# hog_auth_bench transaction corpus. Added from runner/CMakeLists.txt, so it
# inherits the bench directory's variables and include dirs.

add_library(
  whitney_auth_lib STATIC
  corpus.cc
  auth_tier_server.cc
  auth_load.cc
  ${CMAKE_SOURCE_DIR}/hogd/hog_auth/mock_dbauth_rpc.cc
)
target_link_libraries(
  whitney_auth_lib
  PUBLIC
  hogd
  protocol
  hog_auth
  auth_claim
  mldsa_signer
)
target_include_directories(
  whitney_auth_lib
  PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}
  ${CMAKE_BINARY_DIR}
)

# Not registered with hogd_discover_tests, like whitney_runner_test:
# build/build.sh --test runs it.
add_executable(
  whitney_auth_test
  corpus_test.cc
  auth_tier_server_test.cc
  auth_load_test.cc
)
target_link_libraries(
  whitney_auth_test
  whitney_auth_lib
  GTest::gtest
  GTest::gtest_main
)

add_executable(whitney-auth-server whitney_auth_server.cc)
target_link_libraries(whitney-auth-server whitney_auth_lib)
set_property(TARGET whitney-auth-server PROPERTY INTERPROCEDURAL_OPTIMIZATION TRUE)

add_executable(whitney-auth-load whitney_auth_load.cc)
target_link_libraries(whitney-auth-load whitney_auth_lib)
set_property(TARGET whitney-auth-load PROPERTY INTERPROCEDURAL_OPTIMIZATION TRUE)

set_target_properties(
  whitney_auth_test
  whitney-auth-server
  whitney-auth-load
  PROPERTIES
  RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/whitney
)
