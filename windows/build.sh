#!/bin/sh
# Cross-build an x64 Windows installer on Linux from the project root.
set -eu
mkdir -p .blood dist
fetch_checked() {
    if [ ! -e "$2" ]; then
        curl --proto '=https' --proto-redir '=https' -fsSL "$1" -o "$2.part"
        mv "$2.part" "$2"
    fi
    printf '%s  %s\n' "$3" "$2" | sha256sum -c -
}
fetch_checked https://github.com/mstorsjo/llvm-mingw/releases/download/20261215/llvm-mingw-20261215-ucrt-ubuntu-22.04-x86_64.tar.xz .blood/mingw.tar.xz 7f4e94c4c3a22644d55d161c15c3c0cb4aae2373a83af87e460bb8c0af7058be
fetch_checked https://www.sqlite.org/2026/sqlite-tools-win-x64-3550000.zip .blood/sqlite.zip dc37d68b0009281e489531dbd76b078161e5d002a08056ec4f79e6e31542ebfe
mkdir -p .blood/mingw
tar -xJf .blood/mingw.tar.xz --strip-components=1 -C .blood/mingw --wildcards \
    '*/x86_64-w64-mingw32/lib/*' '*/lib/clang/*/lib/windows/libclang_rt.builtins-x86_64.a'
unzip -oq .blood/sqlite.zip sqlite3.exe -d dist
clang --target=x86_64-w64-mingw32 -c windows/msabi.s -o .blood/msabi.o
BLOOD_CPU=generic BLOOD_CC="$PWD/windows/wincc" blood build --target windows-x64 -o dist/wireless.exe
llvm-strip dist/wireless.exe
makensis -V2 windows/installer.nsi
