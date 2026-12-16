/* code and constants in flash at zero, everything writable in ram */
ENTRY(_start)

SECTIONS
{
    . = 0x00000000;
    .text : {
        *(.text.start)
        *(.text*)
        *(.rodata*)
    }
    /DISCARD/ : { *(.ARM.exidx*) *(.ARM.extab*) *(.comment) }

    . = 0x40100000;
    .bss (NOLOAD) : ALIGN(16384) {
        *(.bss*)
        *(COMMON)
    }
    ASSERT(SIZEOF(.data) == 0, "no initialised data: flash is read only")
    __stack_top = 0x40100000;
}
