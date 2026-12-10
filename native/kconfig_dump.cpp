#include <KConfig>
#include <KConfigGroup>
#include <QCoreApplication>
#include <QFile>
#include <QFileInfo>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QStringList>

#include <cstdio>

static void addGroup(const KConfigGroup &group, const QStringList &path, QJsonArray &groups)
{
    QJsonObject entries;
    const auto values = group.entryMap();
    for (auto it = values.cbegin(); it != values.cend(); ++it) {
        entries.insert(it.key(), it.value());
    }

    QJsonObject record;
    record.insert(QStringLiteral("path"), QJsonArray::fromStringList(path));
    record.insert(QStringLiteral("entries"), entries);
    groups.append(record);

    for (const QString &child : group.groupList()) {
        QStringList childPath = path;
        childPath.append(child);
        addGroup(group.group(child), childPath, groups);
    }
}

int main(int argc, char **argv)
{
    QCoreApplication app(argc, argv);
    if (app.arguments().size() != 2) {
        std::fprintf(stderr, "usage: p2s2-kconfig-dump FILE\n");
        return 2;
    }
    const QFileInfo info(app.arguments().at(1));
    const QString fileName = info.absoluteFilePath();
    QFile input(fileName);
    if (!info.isFile() || !input.open(QIODevice::ReadOnly)) {
        std::fprintf(stderr, "cannot read config file\n");
        return 1;
    }
    input.close();

    KConfig config(fileName, KConfig::SimpleConfig);
    QJsonArray groups;
    for (const QString &name : config.groupList()) {
        addGroup(config.group(name), QStringList{name}, groups);
    }
    QJsonObject result;
    result.insert(QStringLiteral("groups"), groups);
    const QByteArray output = QJsonDocument(result).toJson(QJsonDocument::Compact);
    if (std::fwrite(output.constData(), 1, output.size(), stdout) != static_cast<size_t>(output.size())) {
        std::fprintf(stderr, "cannot write config output\n");
        return 1;
    }
    return 0;
}
