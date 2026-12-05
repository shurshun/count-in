[.assets[]
 | select(.state == "uploaded")
 | .name
 | capture("^Count-In-dev-[0-9]+\\.[0-9]+\\.[0-9]+\\.dev(?<number>[1-9][0-9]*)-(windows-x64|macos-arm64)\\.zip$")
 | .number | tonumber]
| max // 0
