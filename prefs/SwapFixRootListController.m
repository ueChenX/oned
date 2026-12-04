/* SwapFix 偏好面板控制器。
   不依赖 SDK 头文件：手动声明宿主 Preferences 进程里的类。
   功能：读取 com.swapfix 偏好里由 daemon 写入的 capacity_mb / created_mb / used_str，
   在设置页底部追加一组“容量上限 / 实际已创建”的显示行。 */

#ifndef nil
#define nil ((id)0)
#endif

@interface NSObject
@end

@interface NSString : NSObject
+ (id)stringWithFormat:(id)fmt, ...;
@end

@interface NSUserDefaults : NSObject
+ (id)standardUserDefaults;
- (id)objectForKey:(id)key;
@end

@interface NSMutableArray : NSObject
+ (id)arrayWithArray:(id)array;
- (void)addObject:(id)obj;
@end

@interface PSSpecifier : NSObject
+ (id)groupSpecifierWithName:(id)name;
- (void)setProperty:(id)value forKey:(id)key;
@end

@interface PSListController : NSObject
- (id)specifiers;
@end

@interface SwapFixRootListController : PSListController
@end

@implementation SwapFixRootListController

- (id)specifiers
{
    id base = [super specifiers];
    id specs = base ? [NSMutableArray arrayWithArray:base] : [NSMutableArray arrayWithArray:nil];

    id defaults = [NSUserDefaults standardUserDefaults];
    id cap = [defaults objectForKey:@"capacity_mb"];
    id created = [defaults objectForKey:@"created_mb"];
    id used = [defaults objectForKey:@"used_str"];

    if (cap == nil) {
        cap = @"?";
    }
    if (created == nil) {
        created = @"?";
    }
    if (used == nil) {
        used = @"?";
    }

    id title = [NSString stringWithFormat:@"Swap 容量上限 %@ MB", cap];
    id footer = [NSString stringWithFormat:@"实际已创建 %@ MB · 已用 %@", created, used];
    id group = [PSSpecifier groupSpecifierWithName:title];
    [group setProperty:footer forKey:@"footerText"];
    [specs addObject:group];

    return specs;
}

@end
