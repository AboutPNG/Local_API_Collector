.text
.globl __chkstk
__chkstk:
 jmp ___chkstk_ms
.data
.globl _fltused
_fltused:
 .long 0x9875
