/* SwapFix 偏好面板控制器（诊断版）。
   同时尝试：加载 Root.plist + 追加状态行 + 追加一个“诊断”行。
   用来判断是类没被使用、还是 Root.plist 加载失败。 */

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
+ (id)array;
+ (id)arrayWithArray:(id)array;
- (void)addObject:(id)obj;
- (void)addObjectsFromArray:(id)array;
@end

@interface PSSpecifier : NSObject
+ (id)groupSpecifierWithName:(id)name;
- (void)setProperty:(id)value forKey:(id)key;
@end

@interface PSListController : NSObject
- (id)loadSpecifiersFromPlistName:(id)name target:(id)target;
@end

@interface SwapFixRootListController : PSListController
@end

@implementation SwapFixRootListController

- (id)specifiers
{
    id loaded = [self loadSpecifiersFromPlistName:@"Root" target:self];
    id specs = [NSMutableArray array];
    if (loaded != nil) {
        [specs addObjectsFromArray:loaded];
    }

    id defaults = [NSUserDefaults standardUserDefaults];
    id cap = [defaults objectForKey:@"capacity_mb"];
    id created = [defaults objectForKey:@"created_mb"];
    id used = [defaults objectForKey:@"used_str"];
    if (cap == nil) { cap = @"?"; }
    if (created == nil) { created = @"?"; }
    if (used == nil) { used = @"?"; }

    id title = [NSString stringWithFormat:@"Swap 容量上限 %@ MB", cap];
    id footer = [NSString stringWithFormat:@"实际已创建 %@ MB · 已用 %@", created, used];
    id group = [PSSpecifier groupSpecifierWithName:title];
    if (group != nil) {
        [group setProperty:footer forKey:@"footerText"];
        [specs addObject:group];
    }

    id diag = [PSSpecifier groupSpecifierWithName:@"诊断"];
    if (diag != nil) {
        id msg = (loaded == nil)
            ? @"控制器已加载，但 loadSpecifiersFromPlistName 返回空（Root.plist 没找到）"
            : @"控制器已加载，Root.plist 也读到了";
        [diag setProperty:msg forKey:@"footerText"];
        [specs addObject:diag];
    }

    return specs;
}

@end
