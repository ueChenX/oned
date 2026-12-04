/* SwapFix 偏好面板控制器（最终尝试版）。
   用更底层的 +preferenceSpecifierNamed:... 创建 group（避免 groupSpecifierWithName 在新系统上返回 nil），
   并在 -init 里往 Preferences 自己的偏好写一个标记，方便确认类是否被实例化。 */

#ifndef nil
#define nil ((id)0)
#endif

@interface NSObject
- (id)init;
@end

@interface NSString : NSObject
+ (id)stringWithFormat:(id)fmt, ...;
@end

@interface NSUserDefaults : NSObject
+ (id)standardUserDefaults;
- (id)objectForKey:(id)key;
- (void)setObject:(id)obj forKey:(id)key;
@end

@interface NSMutableArray : NSObject
+ (id)array;
+ (id)arrayWithArray:(id)array;
- (void)addObject:(id)obj;
- (void)addObjectsFromArray:(id)array;
@end

@interface PSSpecifier : NSObject
+ (id)preferenceSpecifierNamed:(id)name target:(id)target set:(SEL)set get:(SEL)get
                        detail:(Class)detail cell:(long)cell edit:(Class)edit;
+ (id)groupSpecifierWithName:(id)name;
- (void)setProperty:(id)value forKey:(id)key;
@end

@interface PSListController : NSObject
- (id)loadSpecifiersFromPlistName:(id)name target:(id)target;
@end

@interface SwapFixRootListController : PSListController
@end

@implementation SwapFixRootListController

- (id)init
{
    self = [super init];
    if (self != nil) {
        [[NSUserDefaults standardUserDefaults] setObject:@"1" forKey:@"swapfix_panel_init"];
    }
    return self;
}

static id SFGroup(id title)
{
    return [PSSpecifier preferenceSpecifierNamed:title target:nil set:0 get:0
                                          detail:nil cell:0 edit:nil];
}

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
    id group = SFGroup(title);
    if (group != nil) {
        [group setProperty:footer forKey:@"footerText"];
        [specs addObject:group];
    }

    id diag = SFGroup(@"诊断");
    if (diag != nil) {
        id msg = (loaded == nil)
            ? @"Root.plist 没读到，但控制器已工作"
            : @"Root.plist 已读到，控制器正常";
        [diag setProperty:msg forKey:@"footerText"];
        [specs addObject:diag];
    }

    return specs;
}

@end
