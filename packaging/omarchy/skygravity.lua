-- Omarchy bindings and window rules for SkyGravity
-- Add the bindings to ~/.config/hypr/bindings.lua and the window rule to ~/.config/hypr/hyprland.lua.

o.bind("SUPER + ALT + G", "SkyGravity Push-to-Talk", "skygravity run")
o.bind("SUPER + ALT + ESCAPE", "Stop SkyGravity", "pkill -INT -f 'skygravity run'")

o.window({ title = "^SkyGravity Overlay$" }, {
    float = true,
    pin = true,
    no_focus = true,
    no_initial_focus = true,
})
