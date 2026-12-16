-- Omarchy bindings and window rules for SkyGravity
local o = require("omarchy")

o.bind("SUPER + ALT + G", "SkyGravity Push-to-Talk", "skygravity run")
o.bind("SUPER + ALT + ESCAPE", "Stop SkyGravity", "pkill -INT -f 'skygravity run'")

hl.window_rule("^SkyGravity Overlay$", {
    float = true,
    pin = true,
    no_focus = true,
    no_initial_focus = true,
})
