/* NodePulse.app launcher.
 *
 * macOS refuses shell scripts as an app's main executable, so this tiny Mach-O does the
 * one thing the app needs: run `nodepulse app` through your login shell (so PATH, conda
 * and friends are the same as in Terminal) and append its output to ~/.nodepulse/app.log.
 * Built and ad-hoc signed by scripts/install-macos-app.sh.
 */
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

int main(void) {
    const char *home = getenv("HOME");
    const char *shell = getenv("SHELL");
    char dir[1024], log[1100], bin[1100];

    if (!home || !*home) return 1;
    if (!shell || !*shell) shell = "/bin/zsh";
    snprintf(dir, sizeof dir, "%s/.nodepulse", home);
    snprintf(log, sizeof log, "%s/app.log", dir);
    snprintf(bin, sizeof bin, "%s/.local/bin/nodepulse", home);
    mkdir(dir, 0700);

    if (access(bin, X_OK) != 0) {
        execl("/usr/bin/osascript", "osascript", "-e",
              "display alert \"NodePulse is not installed\" message "
              "\"Run scripts/install-macos-app.sh in your nodepulse folder.\"",
              (char *)NULL);
        return 1;
    }
    if (!freopen(log, "a", stdout) || !freopen(log, "a", stderr)) return 1;
    execl(shell, shell, "-lc", "exec \"$HOME/.local/bin/nodepulse\" app", (char *)NULL);
    perror("NodePulse.app: exec login shell");
    return 1;
}
