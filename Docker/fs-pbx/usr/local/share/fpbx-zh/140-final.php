<?php
/**
 * 收尾：多行整段文本、带尾随空格等特殊词条（呼叫中心坐席状态说明）。
 */
$block1 = "Logged Out - Cannot receive queue calls.\n"
    . "Available - Ready to receive queue calls.\n"
    . "Available (On Demand) - State will be set to 'Idle' once the call ends (not automatically set to 'Waiting').\n"
    . "On Break - \tStill Logged in, but will not receive queue calls.";

$zh1 = "已签出——不会接到队列来电。\n"
    . "可用——随时接队列来电。\n"
    . "可用（按需）——通话结束后转为“空闲”，不会自动变成“等待”。\n"
    . "小休——仍处于签入状态，但不接队列来电。";

$block2 = "Idle - Does nothing, no calls are given.\n"
    . "Waiting - Ready to receive calls.\n"
    . "Receiving - A queue call is currently being offered to the agent.\n"
    . "In a queue call - Currently on a queue call.";

$zh2 = "空闲——不派任何电话给它。\n"
    . "等待——已准备好接电话。\n"
    . "振铃中——正有一通队列电话派给该坐席。\n"
    . "队列通话中——正在与队列来电通话。";

return [
    $block1 => $zh1,
    $block2 => $zh2,

    'Number|First,LastNumber|First,Last...' => '号码|姓,名（每行一个号码，可带姓名）',
    'Please provide: Extension Name' => '请填写：分机名称',
    'The recording presents options to the caller. Options match key presses (DTMF digits) from the caller which directs the call to the destinations. ' => '放音告诉来电者有哪些选项，来电者按键（DTMF）后把电话送到对应目标。',
];
