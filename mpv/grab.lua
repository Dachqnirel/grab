-- grab: → коротко = +5 с, удержание = вдвое быстрее, пока держишь (как в YouTube).
local hold_delay = 0.3  -- сколько держать, чтобы включилось ускорение
local step = 5          -- секунд за короткое нажатие
local max_speed = 4

local timer, held, saved

local function flash()
    mp.command("script-binding uosc/flash-timeline")
end

local function right(e)
    if e.event == "down" then
        held = false
        if timer then timer:kill() end
        timer = mp.add_timeout(hold_delay, function()
            held = true
            saved = mp.get_property_number("speed", 1)
            local fast = math.min(saved * 2, max_speed)
            mp.set_property_number("speed", fast)
            mp.osd_message(string.format("▶▶ ×%.1f", fast), 3600)
        end)
    elseif e.event == "up" then
        if timer then timer:kill(); timer = nil end
        if held then
            mp.set_property_number("speed", saved)
            mp.osd_message("", 0)
            held = false
        else
            mp.commandv("seek", step)
            flash()
        end
    elseif e.event == "press" then  -- нажатие без отпускания (например, через IPC)
        mp.commandv("seek", step)
        flash()
    end
end

mp.add_forced_key_binding("RIGHT", "grab-right", right, { complex = true })
