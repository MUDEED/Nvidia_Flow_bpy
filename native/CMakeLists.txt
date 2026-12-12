cmake_minimum_required(VERSION 3.20)
project(flowbake CXX)

set(CMAKE_CXX_STANDARD 14)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

set(FLOW_SDK_DIR "" CACHE PATH "Path to the NVIDIA Flow SDK (the 'flow' folder of NVIDIA-Omniverse/PhysX)")
if(NOT EXISTS "${FLOW_SDK_DIR}/include/nvflowext/NvFlowLoader.h")
  message(FATAL_ERROR "Set FLOW_SDK_DIR to the Flow SDK folder (missing include/nvflowext/NvFlowLoader.h)")
endif()

# flowbake only uses Flow's headers: nvflow.dll / nvflowext.dll are loaded at
# runtime from the folder next to the executable (copied there after the build).
add_executable(flowbake flowbake/flowbake.cpp flowbake/FbkWriter.h flowbake/GeometryReader.h flowbake/StateFile.h flowbake/VulkanQuery.h)
target_include_directories(flowbake PRIVATE
  flowbake
  "${FLOW_SDK_DIR}/include/nvflow"
  "${FLOW_SDK_DIR}/include/nvflowext"
  "${FLOW_SDK_DIR}/external/vulkan")

if(MSVC)
  # static CRT so the exe does not need the VC++ redistributable
  set_property(TARGET flowbake PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
  target_compile_definitions(flowbake PRIVATE _CRT_SECURE_NO_WARNINGS NOMINMAX WIN32_LEAN_AND_MEAN)
  target_compile_options(flowbake PRIVATE /W3 /utf-8)
else()
  target_link_libraries(flowbake PRIVATE ${CMAKE_DL_LIBS})
endif()

# Copy Flow's libraries next to the built exe, so it runs straight from the
# build folder (e.g. when the add-on's "flowbake executable" points here).
if(WIN32)
  set(FLOW_LIB_DIR "${FLOW_SDK_DIR}/_build/windows-x86_64/release")
  set(FLOW_LIBS nvflow.dll nvflowext.dll)
else()
  set(FLOW_LIB_DIR "${FLOW_SDK_DIR}/_build/linux-x86_64/release")
  set(FLOW_LIBS libnvflow.so libnvflowext.so)
endif()
foreach(lib ${FLOW_LIBS})
  if(EXISTS "${FLOW_LIB_DIR}/${lib}")
    add_custom_command(TARGET flowbake POST_BUILD
      COMMAND ${CMAKE_COMMAND} -E copy_if_different "${FLOW_LIB_DIR}/${lib}" "$<TARGET_FILE_DIR:flowbake>")
  endif()
endforeach()

# Optional test: needs NanoVDB headers (openvdb/nanovdb) to build real grids.
set(NANOVDB_INCLUDE_DIR "" CACHE PATH "Folder containing nanovdb/NanoVDB.h (for tests)")
if(NANOVDB_INCLUDE_DIR)
  add_executable(test_fbk_writer tests/test_fbk_writer.cpp)
  set_property(TARGET test_fbk_writer PROPERTY CXX_STANDARD 17)
  # Flow's PNanoVDB.h must win over the one shipped with NanoVDB
  target_include_directories(test_fbk_writer PRIVATE
    flowbake "${FLOW_SDK_DIR}/include/nvflow" "${NANOVDB_INCLUDE_DIR}")
endif()
