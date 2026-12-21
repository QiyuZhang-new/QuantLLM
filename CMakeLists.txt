cmake_minimum_required(VERSION 3.16)
project(tokenx_core LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

option(TOKENX_SANITIZE "Enable AddressSanitizer and UndefinedBehaviorSanitizer" OFF)

set(TOKENX_CORE_SOURCES
    core/src/types.cpp
    core/src/ledger.cpp
    core/src/book.cpp
    core/src/matching.cpp
    core/src/task.cpp
    core/src/engine.cpp
)

add_library(tokenx_core STATIC ${TOKENX_CORE_SOURCES})
target_include_directories(tokenx_core PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/core/include)
target_compile_options(tokenx_core PRIVATE -Wall -Wextra -Wpedantic)

if(TOKENX_SANITIZE)
    target_compile_options(tokenx_core PRIVATE -fsanitize=address,undefined -fno-omit-frame-pointer)
    target_link_options(tokenx_core PUBLIC -fsanitize=address,undefined)
endif()

find_package(Python3 COMPONENTS Interpreter Development REQUIRED)
add_library(_core MODULE core/bindings/module.cpp)
target_link_libraries(_core PRIVATE tokenx_core Python3::Module)
set_target_properties(_core PROPERTIES PREFIX "" OUTPUT_NAME "_core")

enable_testing()
add_executable(test_tokenx_core core/tests/test_core.cpp)
target_link_libraries(test_tokenx_core PRIVATE tokenx_core)
add_test(NAME tokenx_core_tests COMMAND test_tokenx_core)
