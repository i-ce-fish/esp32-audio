#pragma once
#include <stdbool.h>

// 仅由连接任务调用，返回值在下一次调用前有效。
const char *service_endpoint(bool refresh);
