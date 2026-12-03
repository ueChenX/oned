/* SwapFix 偏好面板控制器。
   不用任何 SDK 头文件：只声明宿主 Preferences 进程里已有的类，
   父类符号运行时由 dyld 从 Preferences 进程解析。 */

@interface NSObject
@end

@interface PSListController : NSObject
@end

@interface SwapFixRootListController : PSListController
@end

@implementation SwapFixRootListController
@end
