// Stand-in for the Modding API's Assembly-CSharp.dll.
public static class Constants { public const string GAME_VERSION = "1.5.78.11833"; }
namespace Modding {
    public class ModHooks {
        private const int _modVersion = 77;
        public static string ModVersion { get { return Constants.GAME_VERSION + "-" + _modVersion; } }
    }
}
