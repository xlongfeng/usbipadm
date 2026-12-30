cmake_minimum_required(VERSION 3.16)
project(usbipadm VERSION 0.1.0 LANGUAGES CXX)

include(GNUInstallDirs)
add_executable(usbipadm src/main.cpp)
target_compile_features(usbipadm PRIVATE cxx_std_17)
target_compile_options(usbipadm PRIVATE -Wall -Wextra -Wpedantic)
install(TARGETS usbipadm RUNTIME DESTINATION ${CMAKE_INSTALL_SBINDIR})
install(FILES LICENSE DESTINATION ${CMAKE_INSTALL_DOCDIR})
configure_file(packaging/usbipadm.service.in usbipadm.service @ONLY)
install(FILES ${CMAKE_CURRENT_BINARY_DIR}/usbipadm.service DESTINATION lib/systemd/system)
configure_file(packaging/install-config.cmake.in install-config.cmake @ONLY)
install(SCRIPT ${CMAKE_CURRENT_BINARY_DIR}/install-config.cmake)

include(CTest)
if(BUILD_TESTING)
  find_package(Python3 COMPONENTS Interpreter REQUIRED)
  add_executable(scan_test_driver tests/scan_driver.cpp)
  target_compile_features(scan_test_driver PRIVATE cxx_std_17)
  target_compile_options(scan_test_driver PRIVATE -Wall -Wextra -Wpedantic)
  add_test(NAME integration
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/integration.py
      $<TARGET_FILE:usbipadm> $<TARGET_FILE:scan_test_driver> ${CMAKE_CURRENT_BINARY_DIR})
endif()
