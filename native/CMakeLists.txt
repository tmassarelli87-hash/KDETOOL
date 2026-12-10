cmake_minimum_required(VERSION 3.16)
project(p2s2_kconfig_dump LANGUAGES CXX)

find_package(Qt6 REQUIRED COMPONENTS Core)
find_package(KF6Config REQUIRED)

add_executable(p2s2-kconfig-dump kconfig_dump.cpp)
target_compile_features(p2s2-kconfig-dump PRIVATE cxx_std_17)
target_link_libraries(p2s2-kconfig-dump PRIVATE Qt6::Core KF6::ConfigCore)
install(TARGETS p2s2-kconfig-dump RUNTIME DESTINATION bin)
