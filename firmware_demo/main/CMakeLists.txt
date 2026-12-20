# Registers main.c as the "main" component. INCLUDE_DIRS "." lets main.c
# find robot_id.h (generated per unit by FlashLine) in this same folder.
idf_component_register(SRCS "main.c"
                       INCLUDE_DIRS ".")

# Extra compiler warnings, checked by FlashLine's compile + static-check gates.
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra)
