-- Omarchy bindings and window rules for SkyGravity
-- Add the bindings to ~/.config/hypr/bindings.lua and the window rule to ~/.config/hypr/hyprland.lua.

o.bind("SUPER + ALT + G", "SkyGravity Push-to-Talk", "sh -c 'command -v skygravity >/dev/null 2>&1 && exec skygravity run --ptt || exec ~/.skygravity/venv/bin/skygravity run --ptt'")
o.bind("SUPER + ALT + ESCAPE", "Stop SkyGravity", "pkill -INT -f 'skygravity run'")

o.window({ title = "^SkyGravity Overlay$" }, {
    float = true,
    pin = true,
    no_focus = true,
    no_initial_focus = true,
})
